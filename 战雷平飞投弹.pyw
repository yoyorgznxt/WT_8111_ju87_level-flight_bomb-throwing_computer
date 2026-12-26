import math
import queue
import sys
import threading
import time
from dataclasses import dataclass, replace
from types import MappingProxyType

import requests
import tkinter as tk
from tkinter import ttk

if sys.platform == 'win32':
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

# ====================== 配置区域 ======================
WT_API_URL = 'http://localhost:8111'  # 本地 8111 接口
REQUEST_TIMEOUT = 0.30  # HTTP 单次请求超时（秒）
TELEMETRY_INTERVAL = 0.01  # 遥测数据获取间隔（秒）
MAP_OBJECT_INTERVAL = 0.01  # 地图对象获取间隔（秒）
MAP_INFO_INTERVAL = 60.00  # 地图信息获取间隔（秒）
UI_INTERVAL = 0.01  # UI 更新间隔（秒）
G = 9.81  # 重力加速度（m/s²）
# 预设参数：m = 质量（kg），S = 阻力面积参数（m²），Cd = 阻力系数。
# 只读映射避免一个线程在读取参数时被另一个线程改写。
BOMB_PRESETS = MappingProxyType({
    name: MappingProxyType(params) for name, params in {
        'SC50': {'m': 50, 'S': 0.03237, 'Cd': 0.02},
        'SC250': {'m': 250, 'S': 0.10636, 'Cd': 0.07},
        'SC500': {'m': 500, 'S': 0.16403, 'Cd': 0.097},
        'SC1000': {'m': 1000, 'S': 0.34212, 'Cd': 0.134},
        'SC1800': {'m': 1832, 'S': 0.34212, 'Cd': 0.134},
        'FLAM250': {'m': 110, 'S': 0.10636, 'Cd': 0.07},
        'FLAM500': {'m': 225, 'S': 0.16403, 'Cd': 0.07},
    }.items()
})

# 以下数据对象均不可变，便于在后台计算与界面线程之间安全交接。
@dataclass(frozen=True)
class Measurement:
    """一次遥测快照。"""
    radar_height: float = 0.0  # 雷达高度（近似离地高度，m）
    altitude: float = 0.0  # 实际高度（海拔高度，m）
    speed: float = 0.0  # 指示速度（km/h）
    slant: float = 0.0  # 炸弹落地斜距（m）
    fall_time: float = 0.0  # 炸弹预计落地时间（秒）

@dataclass(frozen=True)
class Range:
    """战区参考距离和方位；valid=False 时界面显示占位符。"""
    horizontal: float = 0.0  # 水平距离（m）
    slant: float = 0.0  # 斜距（m）
    bearing: float = 0.0  # 方位角（度）
    compass: str = ''  # 方位文字
    valid: bool = False

@dataclass(frozen=True)
class MapInput:
    """提供给工作模型的只读地图输入。"""
    token: int
    version: int
    bounds: tuple
    player: tuple
    points: tuple
    selected_point: tuple | None

def check_numbers(*values):
    """拒绝 NaN、无穷值以及布尔值冒充的数值。"""
    return all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in values)

def get_air_density(altitude):
    """用 ISA 标准大气模型和海拔高度（m）计算空气密度（kg/m³）。"""
    if altitude < 11000:
        temperature = 288.15 - 0.0065 * altitude  # 对流层温度（K）
        pressure = 101325 * (temperature / 288.15) ** 5.25588  # 气压（Pa）
        return pressure / (287.058 * temperature)  # 理想气体密度
    return 0.3639  # 11 km 以上使用固定近似值

def calculate_slant(height, altitude, speed_kmh, bomb):
    """从给定的近似离地高度平飞释放，计算弹道参考斜距（m）和落地时间（秒）。"""
    if height < 10 or speed_kmh < 10:
        return 0.0, 0.0
    v0 = speed_kmh / 3.6  # km/h 转 m/s
    mass, area, drag_coefficient = (float(bomb[key]) for key in ('m', 'S', 'Cd'))
    rho = get_air_density(altitude)  # 空气密度按海拔计算；积分的 y 则从离地高度开始
    dt = 0.01  # Euler 固定步长（秒）
    x, y = 0.0, height  # x 水平位移（m）；y 近似离地高度（m）
    vx, vy = v0, 0.0  # 初始按水平速度释放
    elapsed = 0.0  # 累计飞行时间（秒）
    iteration = 0
    while y > 0:
        speed = math.hypot(vx, vy)
        if speed < 0.1:
            break
        # 飞行时阻力与速度平方成正比，方向与合速度相反。
        drag = 0.5 * rho * drag_coefficient * area * speed ** 2
        vx += (-drag * vx / (speed * mass)) * dt
        vy += (-G - drag * vy / (speed * mass)) * dt
        x += vx * dt
        y += vy * dt
        elapsed += dt
        iteration += 1
        if iteration % 50 == 0:
            time.sleep(0)  # 长时间积分时让出执行权
    return math.hypot(x, height), elapsed  # 炸弹出舱时的近似离地高度 + 水平落点位移

# ===================== WT 8111 API 数据解析 =====================
def telemetry(state, indicators=None):
    """解析 /state 和备用 /indicators，返回近似离地高度、海拔和速度。"""
    if not isinstance(state, dict) or state.get('valid') is not True:
        return None
    try:
        raw_h = state.get('H, m')
        altitude = 0.0 if raw_h is None else float(raw_h)  # /state 的 H 用作海拔；若缺失保留旧数值。
        speed = 0.0
        for key in ('TAS, km/h', 'IAS, km/h'):  # 有 TAS 时优先于 IAS
            if state.get(key) is not None:
                speed = float(state[key])
                break
        if not check_numbers(altitude, speed):
            return None
        # 只在主速度为零/未给出时回退到备用仪表，false 与零速度区分。
        if speed == 0 and isinstance(indicators, dict) and indicators.get('valid') is True:
            raw_speed = indicators.get('speed')
            if raw_speed is not None:
                speed = float(raw_speed)
        if not check_numbers(speed):
            return None
    except (TypeError, ValueError, OverflowError):
        return None
    # 8111 未提供离地高度；以海平面为参照估算 30 m 的基准海拔。
    return altitude - 30.0, altitude, speed

def map_objects(raw):
    """从战术对象数组解析玩家和轰炸点，过滤坏快照。"""
    if not isinstance(raw, list):
        return None
    try:
        player = next(obj for obj in raw if isinstance(obj, dict) and obj.get('icon') == 'Player')
        p = float(player['x']), float(player['y'])  # /map_obj.json 的归一化坐标
        zones = []
        for obj in raw:
            if not isinstance(obj, dict):
                continue
            if obj.get('icon') == 'bombing_point' or obj.get('type') == 'bombing_point':
                point = float(obj['x']), float(obj['y'])
                if not check_numbers(*point):
                    return None
                if point not in zones:  # 按坐标去重，同坐标保留首次出现的顺序。
                    zones.append(point)
    except (KeyError, TypeError, ValueError, OverflowError, StopIteration):
        return None
    return (p, tuple(zones)) if check_numbers(*p) else None

def map_bounds(raw):
    """解析 /map_info.json 的世界坐标范围（米），供归一化坐标换算。"""
    if not isinstance(raw, dict) or raw.get('valid') is not True:
        return None
    try:
        lo, hi = tuple(float(x) for x in raw['map_min']), tuple(float(x) for x in raw['map_max'])
        if len(lo) != 2 or len(hi) != 2 or not check_numbers(*lo, *hi):
            return None
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    return lo[0], lo[1], hi[0], hi[1]

def zone_range(bounds, player, point, radar_height):
    """归一化坐标变成米制位移，求战区水平距、斜距和方位。"""
    if bounds is None or player is None or point is None:
        return Range()
    if not check_numbers(*bounds, *player, *point) or not check_numbers(radar_height) or radar_height < 0:
        return Range()
    lx, ly, ux, uy = bounds
    bounds = ((lx, ly), (ux, uy))  # 世界坐标下限 / 上限
    lo, hi = bounds
    # 先乘以地图范围；坐标差经过尺度变换后才是以米计的世界位移。
    dx = (point[0] - player[0]) * (hi[0] - lo[0])
    dy = (point[1] - player[1]) * (hi[1] - lo[1])
    try:
        horizontal = math.hypot(dx, dy)  # 水平距离（勾股定理）
        bearing = (math.degrees(math.atan2(dx, -dy)) + 360.0) % 360.0  # 地图上方为北
        slant = math.hypot(horizontal, radar_height)  # 斜距：水平距离 + 离地高度
        direction = ('N', 'NE', 'E', 'SE', 'S', 'SW', 'W', 'NW')[round(bearing / 45.0) % 8]  # 方位文字
    except (ValueError, OverflowError):
        return Range()
    return Range(horizontal, slant, bearing, direction, check_numbers(horizontal, slant, bearing))

def zone_labels(points):
    """给下拉选项编号，括号内为不随名称改变的坐标。"""
    return tuple(f'战区 {i}  ({x:.3f},{y:.3f})' for i, (x, y) in enumerate(points, 1))

class LocalAPI:
    """调用本地 API；requests 会话只由工作线程使用，不入锁等待 UI。"""
    def __init__(self, session=None, url=WT_API_URL):
        self.session = requests.Session() if session is None else session
        self.url = url
    def get(self, endpoint):
        try:
            response = self.session.get(f'{self.url}/{endpoint}', timeout=REQUEST_TIMEOUT)
            response.raise_for_status()
            return response.json()
        except Exception:
            return None
    def telemetry(self):
        state = self.get('state')
        values = telemetry(state)
        if values is not None and values[2] != 0.0:
            return values
        return telemetry(state, self.get('indicators'))  # 备用仪表请求只在需要时发出

@dataclass(frozen=True)
class View:
    """界面显示用的只读视图；version 是地图代次，token 是选区代次。"""
    token: int  # 临时占位或地图代次哨兵，不等同于用户选区
    version: int
    bounds: tuple | None
    player: tuple | None
    points: tuple
    selected_point: tuple | None  # 当前帧可见的选中坐标；可能暂时为空
    options: tuple  # 对应列表顺序的显示文字
    distance: Range
    selected: tuple | None = None  # 用户选择的稳定（token, 坐标）；暂缺项时仍可保留
    alive: bool = False  # 当前帧确实有有效的战区距离
    map_index: int = 0  # 首张点位快照默认选第一项时使用
    owner: tuple = ()  # 用户选区所属的（地图范围, 点位索引）；重排时随坐标迁移。

    def remember_choice(self, point, version):
        """登记用户选择，距离只能等下一帧由同组快照计算。"""
        token = self.token + 1
        owner = (self.bounds, self.points.index(point)) if point in self.points else ()
        return replace(self, selected=(token, point), token=token, version=version,
                       selected_point=point if point in self.points else None,
                       owner=owner, alive=False, distance=Range())

@dataclass(frozen=True)
class Result:
    view: View
    bomb: str
    measurement: Measurement
    zone: Range

class Engine:
    """模型只由遥测线程变更。UI 提交一次完整地图，不直接被数据线程修改。"""
    def __init__(self):
        self.inbox = queue.SimpleQueue()
        self.result = None  # Only this worker writes the reference; UI reads once with a local binding.
        self.view = View(0, 0, None, None, (), None, (), Range())
        self.next_token = 0
        self.next_map = 0
        self.telemetry_token = 0
        self.bomb = 'SC50'


    def add(self, name, data):
        """把界面改动放入算力线程队列；调用者不直接写模型。"""
        self.inbox.put((name, data))

    def apply_objects(self, raw):
        """结合当前视图里的玩家和战区快照处理地图对象，不改变用户选区身份。"""
        parsed = map_objects(raw)
        if parsed is None or self.view.bounds is None:
            return
        player, points = parsed
        # 地图列表只改变视图版次；用户点选的令牌和坐标不经后台重新推断。
        if self.view.selected is None and self.view.map_index == 1 and points:
            # 第一张真实点位快照默认选中首项，只设置初始值、不占用用户选择令牌。
            point = points[0]
        else:
            point = self.view.selected[1] if self.view.selected is not None and self.view.selected[1] in points else None
        already_same = self.view.player == player and self.view.points == points
        owner = self.view.owner
        stale_owner = bool(owner) and owner != (self.view.bounds, points.index(point) if point in points else -1)
        if already_same and not stale_owner:
            return  # 相同坐标的重复帧不必重置已经完成的一轮测距
        self.next_map += 1
        self.view = replace(self.view, version=self.next_map, player=player, points=points, options=zone_labels(points),
                            selected_point=point if point in points else None, distance=Range(),
                            alive=point in points, map_index=self.view.map_index, owner=owner)

    def drain(self):
        # 只由遥测线程在此消费命令；旧 UI 帧的版本不能覆盖新的地图或选区。
        while True:
            try:
                name, data = self.inbox.get_nowait()
            except queue.Empty:
                return
            if name == 'bomb' and data in BOMB_PRESETS:
                self.bomb = data
                return  # 立即交付新弹种：旧帧包含旧型号，UI 不再回显它
            elif name == 'bounds':
                if data is not None and data != self.view.bounds:
                    self.next_token += 1
                    self.next_map += 1
                    self.view = View(self.next_token, self.next_map, data, None, (), None, (), Range(), map_index=self.next_token)
            elif name == 'objects':
                self.apply_objects(data)
            elif name == 'select':
                version, point = data
                if version != self.view.version:
                    continue
                self.view = self.view.remember_choice(point, version)
            else:
                raise ValueError('expected a map, bomb, selection or pull command')

    def publish(self, measurement):
        """把一次遥测和此时的地图/弹种合成一帧，避免界面混用不同轮次的数字。"""
        self.drain()
        view = self.view
        if view.selected is not None and view.selected[0] == view.token and view.selected[1] in view.points:
            point = view.selected[1]  # 手选优先；同代次地图内按坐标取实际点
        else:
            point = view.selected_point  # 初始项或尚未消失重现已完成的选区
        distance = zone_range(view.bounds, view.player, point, measurement.radar_height)
        view = replace(view, selected_point=point if view.points and point in view.points else None,
                       distance=distance, alive=distance.valid)
        # 低于最低离地高度/速度时，炸弹和战区不提供可参考数值。
        if measurement.radar_height < 10 or measurement.speed < 10:
            slant, fall = 0.0, 0.0
        else:
            slant, fall = calculate_slant(measurement.radar_height, measurement.altitude, measurement.speed, BOMB_PRESETS[self.bomb])
        measured = Measurement(measurement.radar_height, measurement.altitude, measurement.speed, slant, fall)
        self.view = view
        self.result = Result(view, self.bomb, measured, distance)  # 整帧发布后，界面原子地取走引用
        return self.result

class Worker:
    """两个后台循环只取数、调用模型并发布结果；不操作任何 Tk 对象。"""
    def __init__(self, api=None):
        self.api = LocalAPI() if api is None else api
        self.stop = threading.Event()
        self.engine = Engine()
        self.running = False
        self.latest = None  # UI 一次取走；旧帧不再次显示
        self.threads = ()

    def telemetry_loop(self):
        while not self.stop.is_set():
            values = self.api.telemetry()
            if values is not None:
                try:
                    self.latest = self.engine.publish(Measurement(*values))
                except (TypeError, ValueError, OverflowError):
                    pass
            time.sleep(TELEMETRY_INTERVAL)

    def map_loop(self):
        """按 MAP_INFO_INTERVAL 获取地图范围以换算距离；对象坐标获取频率与遥测分开。"""
        last_info = None
        while not self.stop.is_set():
            now = time.monotonic()
            if last_info is None or now - last_info >= MAP_INFO_INTERVAL:
                raw_info = self.api.get('map_info.json')
                bounds = map_bounds(raw_info)
                if bounds is not None:
                    self.engine.add('bounds', bounds)
                    if self.stop.is_set():
                        break
                    self.engine.drain()
                last_info = now
            raw = self.api.get('map_obj.json')
            if raw is not None:
                self.engine.add('objects', raw)
                if self.stop.is_set():
                    break
                self.engine.drain()
            time.sleep(MAP_OBJECT_INTERVAL)

    def start(self):
        if self.running:
            return
        self.stop.clear()
        self.running = True
        self.threads = (threading.Thread(target=self.telemetry_loop, daemon=True),
                        threading.Thread(target=self.map_loop, daemon=True))
        for thread in self.threads:
            thread.start()

    def close(self):
        self.stop.set()
        self.running = False

class Window:
    """主线程独占 Tk 变量、标签与原生控件。只通过 worker 状态交换消息。"""
    def __init__(self, root, worker):
        self.root = root
        self.worker = worker
        # 悬浮窗口：置顶并半透明，方便在游戏中读距离。
        self.root.title('平飞投弹计算器')
        self.root.geometry('330x540')
        self.root.attributes('-topmost', True)
        self.root.attributes('-alpha', 0.9)
        self.bomb = tk.StringVar(value='SC50')
        self.zone = tk.StringVar(value='选择战区')
        self.options = {}
        self.view_key = None
        self.last = None
        self.last_bomb = None
        self.last_signature = None
        self.running = True
        self._poll_id = None
        self.setup()
        self.bomb.trace_add('write', self._change_bomb)

    def setup(self):
        """在 Tk 主线程创建两层选择框、主数据区和战区数据标签。"""
        main = tk.Frame(self.root)
        main.pack(fill=tk.BOTH, expand=True, padx=8, pady=5)
        self.main = main
        # 炸弹切换：只读下拉框，变更弹种不改变当前战区。
        row = tk.Frame(main); row.pack(fill=tk.X, pady=3)
        tk.Label(row, text='炸弹:', font=('Microsoft YaHei', 10)).pack(side=tk.LEFT)
        self.bomb_box = ttk.Combobox(row, textvariable=self.bomb, values=tuple(BOMB_PRESETS),
                                     state='readonly', width=10, font=('Microsoft YaHei', 10))
        self.bomb_box.pack(side=tk.LEFT, padx=5)
        # 战区切换：选项文字取最新列表，回调按坐标而不是编号提交选区。
        row = tk.Frame(main); row.pack(fill=tk.X, pady=3)
        tk.Label(row, text='战区:', font=('Microsoft YaHei', 10)).pack(side=tk.LEFT)
        self.zone_box = ttk.Combobox(row, textvariable=self.zone, values=(),
                                     state='readonly', width=18, font=('Microsoft YaHei', 10))
        self.zone_box.pack(side=tk.LEFT, padx=5)
        self.zone_box.bind('<<ComboboxSelected>>', self._select)
        for attribute, title in [('lbl_bomb', ''), ('val_radar', '离地高度:'), ('val_altitude', '实际高度:'),
                                 ('val_speed', '速度:'), ('val_slant', '斜距:'), ('val_togo', '预计落地时间:'), ('lbl_zone', ''),
                                 ('val_bp_horiz', '水平距离:'), ('val_bp_slant', '斜距'), ('val_bp_bearing', '方位:')]:
            row = tk.Frame(main); row.pack(fill=tk.X)
            tk.Label(row, text=title, font=('Microsoft YaHei', 11), fg='red' if '斜距' in title else 'black').pack(side=tk.LEFT)
            label = tk.Label(row, text='--', font=('Microsoft YaHei', 11, 'bold'))
            label.pack(side=tk.LEFT)
            setattr(self, attribute, label)

    def _change_bomb(self, *_):
        """切换弹种时只发命令，后台用同一地图快照重新计算斜距和落地时间。"""
        self.worker.engine.add('bomb', self.bomb.get())

    def _select(self, event=None):
        """交回当前地图代次和点坐标，使用已冻结的选项映射而非下拉框索引。"""
        label = self.zone.get()
        if label in self.options:
            self.worker.engine.add('select', (self.view_key, self.options[label]))

    def render(self, result=None):
        """在 Tk 主线程绘制一个完整结果，不执行物理计算或发网络请求。"""
        result = self.worker.engine.result if result is None else result
        if result is None:
            return
        view = result.view
        # 新地图快照到来才重建选项；同名旧选项不会污染当前列表。
        if self.view_key != view.version:
            self.view_key = view.version
            self.options = dict(zip(zone_labels(view.points), view.points))
            self.zone_box['values'] = tuple(self.options)
        # 暂缺目标时显示占位，不将显示框当作已确认的有效测距。
        if view.alive and view.selected_point in view.points:
            self.zone.set(zone_labels(view.points)[view.points.index(view.selected_point)])
        else:
            self.zone.set('选择战区')
        r = result.zone
        m = result.measurement
        # 显示文本和底层的有效标志来自同一帧；数值按标签精度显示。
        # 只有内容改变时才 config，减少重复的 Tk 重绘。
        texts = (f'[{result.bomb}]', f'{m.radar_height:.0f}m', f'{m.altitude:.0f}m', f'{m.speed:.0f}km/h',
                 f'{m.slant:.0f}m', f'{m.fall_time:.1f}s', f'[{self.zone.get()}]',
                 f'{r.horizontal:.0f}m' if r.valid else '--', f'{r.slant:.0f}m' if r.valid else '--',
                 f'{r.bearing:.1f}°({r.compass})' if r.valid else '--')
        if texts != self.last:
            for label, text in zip((self.lbl_bomb, self.val_radar, self.val_altitude, self.val_speed, self.val_slant,
                                    self.val_togo, self.lbl_zone, self.val_bp_horiz, self.val_bp_slant, self.val_bp_bearing), texts):
                label.config(text=text)
            self.last = texts

    def poll(self):
        """由 Tk 自己的定时调度读工作结果，不在主线程等待网络或积分。"""
        self.render()
        if self.running:
            self._poll_id = self.root.after(int(UI_INTERVAL * 1000), self.poll)

    def start(self):
        """先启动后台取数，再进入 Tk 主循环。"""
        self.worker.start()
        self.root.protocol('WM_DELETE_WINDOW', self.close)
        self._poll_id = self.root.after(int(UI_INTERVAL * 1000), self.poll)
        self.root.mainloop()

    def close(self):
        """关闭窗口信号：后台停止取数，取消下一次 UI 轮询，再销毁根窗口。"""
        if self.running:
            self.running = False
            self.worker.close()
            if self._poll_id is not None:
                self.root.after_cancel(self._poll_id)
                self._poll_id = None
        self.root.destroy()

# 程序入口：仅玩家选择战区，程序计算并显示参考值，不自动投弹。
if __name__ == '__main__':
    root = tk.Tk()
    worker = Worker()
    Window(root, worker).start()
