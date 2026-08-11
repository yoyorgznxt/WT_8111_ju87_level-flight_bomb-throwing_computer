import time
import math
import threading
import ctypes
import sys
import requests
import tkinter as tk
from tkinter import ttk

# 启用 Windows高 DPI 感知，防止 UI 模糊
if sys.platform == 'win32':
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

# ====================== 配置区域 ======================
WT_API_URL = "http://localhost:8111"

REQUEST_TIMEOUT = 0.30
TELEMETRY_INTERVAL = 0.01  # 遥测数据获取间隔（秒）
MAP_OBJECT_INTERVAL = 0.01  # 地图对象获取间隔（秒）
MAP_INFO_INTERVAL = 60.00  # 地图信息获取间隔（秒）
UI_INTERVAL = 0.01  # UI 更新间隔（秒）
G = 9.81
BOMB_RELEASE_DELAY = 0.5  # 投弹爪释放延迟（秒），斯图卡机械延迟

BOMB_PRESETS = {
    "SC50": {"m": 50, "S": 0.03237, "Cd": 0.02},
    "SC250": {"m": 250, "S": 0.10636, "Cd": 0.07},
    "SC500": {"m": 500, "S": 0.16403, "Cd": 0.097},
    "SC1000": {"m": 1000, "S": 	0.34212, "Cd": 0.134},
    "SD10": {"m": 10, "S": 0.09294, "Cd": 0.006},
    "SD50": {"m": 50, "S": 0.03237, "Cd": 0.006},
    "SD70": {"m": 66, "S": 0.03237, "Cd": 0.006},
    "FLAM250": {"m": 110, "S": 0.10636, "Cd": 0.07},
    "FLAM500": {"m": 225, "S": 0.16403, "Cd": 0.07},
}
# ======================================================

class BombCalculator:
    def __init__(self):
        self.running = True
        self.radar_height = 0.0  # 雷达高度（离地高度）
        self.altitude = 0.0      # 实际高度（海拔高度）
        self.speed = 0.0
        self.slant = 0.0
        self.time_to_ground = 0.0  # 炸弹落地时间

        # 战区距离数据（由 update_loop 计算后填入）
        self.bp_horizontal = 0.0
        self.bp_slant = 0.0
        self.bp_bearing = 0.0
        self.bp_compass = "N"
        self.bp_valid = False
        self.release_delay_slant = 0.0  # 投弹爪等效斜距（考虑延迟后的实际投弹斜距）

        # 悬浮窗口
        self.root = tk.Tk()
        self.root.title("平飞投弹计算器")
        self.root.geometry("330x540")
        self.root.attributes("-topmost", True)
        self.root.attributes("-alpha", 0.9)

        self.current_bomb = tk.StringVar(value=list(BOMB_PRESETS.keys())[0])
        self.current_bp = tk.StringVar(value="选择战区")
        self.bombing_points_data = []
        self.player_map_pos = None
        self.map_info_data = None
        self._last_map_info_time = 0
        self._map_info_fetching = False
        self.session = requests.Session()

        # 监听窗口大小变化
        self.root.bind('<Configure>', self.on_window_resize)

        # 使用Frame来组织布局
        self.main_frame = tk.Frame(self.root)
        self.main_frame.pack(fill=tk.BOTH, expand=True, padx=8, pady=5)

        # 炸弹切换
        bomb_frame = tk.Frame(self.main_frame)
        bomb_frame.pack(fill=tk.X, pady=(0, 3))
        tk.Label(bomb_frame, text="炸弹:", font=("Microsoft YaHei", 10)).pack(side=tk.LEFT)
        bomb_combo = ttk.Combobox(bomb_frame, textvariable=self.current_bomb,
                                  values=list(BOMB_PRESETS.keys()), state="readonly",
                                  font=("Microsoft YaHei", 10), width=10)
        bomb_combo.pack(side=tk.LEFT, padx=5)

        # 战区切换
        bp_frame = tk.Frame(self.main_frame)
        bp_frame.pack(fill=tk.X, pady=(0, 5))
        tk.Label(bp_frame, text="战区:", font=("Microsoft YaHei", 10)).pack(side=tk.LEFT)
        self.bp_combo = ttk.Combobox(bp_frame, textvariable=self.current_bp,
                                     values=[], state="readonly",
                                     font=("Microsoft YaHei", 10), width=18)
        self.bp_combo.pack(side=tk.LEFT, padx=5)
        self.bp_combo.bind('<<ComboboxSelected>>', self.on_bp_selected)

        # ---- 固定文本 + 动态数值 分离式布局 ----
        font_label = ("Microsoft YaHei", 11)
        font_value = ("Microsoft YaHei", 11, "bold")

        # 主数据区
        data_frame = tk.Frame(self.main_frame)
        data_frame.pack(fill=tk.X, pady=(0, 5))

        self.lbl_bomb = tk.Label(data_frame, text="", font=font_label, anchor='w')
        self.lbl_bomb.pack(fill=tk.X)

        row1 = tk.Frame(data_frame)
        row1.pack(fill=tk.X)
        tk.Label(row1, text="离地高度:", font=font_label).pack(side=tk.LEFT)
        self.val_radar = tk.Label(row1, text="0m", font=font_value)
        self.val_radar.pack(side=tk.LEFT)

        row2 = tk.Frame(data_frame)
        row2.pack(fill=tk.X)
        tk.Label(row2, text="实际高度:", font=font_label).pack(side=tk.LEFT)
        self.val_altitude = tk.Label(row2, text="0m", font=font_value)
        self.val_altitude.pack(side=tk.LEFT)

        row3 = tk.Frame(data_frame)
        row3.pack(fill=tk.X)
        tk.Label(row3, text="速度:", font=font_label).pack(side=tk.LEFT)
        self.val_speed = tk.Label(row3, text="0km/h", font=font_value)
        self.val_speed.pack(side=tk.LEFT)

        row4 = tk.Frame(data_frame)
        row4.pack(fill=tk.X)
        tk.Label(row4, text="斜距:", font=font_label, fg="red").pack(side=tk.LEFT)
        self.val_slant = tk.Label(row4, text="0m", font=font_value, fg="red")
        self.val_slant.pack(side=tk.LEFT)

        row5 = tk.Frame(data_frame)
        row5.pack(fill=tk.X)
        tk.Label(row5, text="预计落地时间:", font=font_label).pack(side=tk.LEFT)
        self.val_togo = tk.Label(row5, text="0s", font=font_value)
        self.val_togo.pack(side=tk.LEFT)

        # 分隔线
        tk.Frame(self.main_frame, relief='sunken', height=1).pack(fill=tk.X, pady=5)

        # 战区数据区
        tk.Label(self.main_frame, text="[战区数据]", font=font_label).pack(anchor='w')

        bp_row1 = tk.Frame(self.main_frame)
        bp_row1.pack(fill=tk.X)
        tk.Label(bp_row1, text="水平距离:", font=font_label).pack(side=tk.LEFT)
        self.val_bp_horiz = tk.Label(bp_row1, text="0m", font=font_value)
        self.val_bp_horiz.pack(side=tk.LEFT)

        bp_row2 = tk.Frame(self.main_frame)
        bp_row2.pack(fill=tk.X)
        tk.Label(bp_row2, text="斜距", font=font_label, fg="red").pack(side=tk.LEFT)
        self.val_bp_slant = tk.Label(bp_row2, text="0m", font=font_value, fg="red")
        self.val_bp_slant.pack(side=tk.LEFT)

        bp_row2_5 = tk.Frame(self.main_frame)
        bp_row2_5.pack(fill=tk.X)
        tk.Label(bp_row2_5, text="投弹爪斜距:", font=font_label, fg="orange").pack(side=tk.LEFT)
        self.val_release_delay = tk.Label(bp_row2_5, text="0m", font=font_value, fg="orange")
        self.val_release_delay.pack(side=tk.LEFT)

        bp_row3 = tk.Frame(self.main_frame)
        bp_row3.pack(fill=tk.X)
        tk.Label(bp_row3, text="方位:", font=font_label).pack(side=tk.LEFT)
        self.val_bp_bearing = tk.Label(bp_row3, text="0°", font=font_value)
        self.val_bp_bearing.pack(side=tk.LEFT)

        # 分隔线
        tk.Frame(self.main_frame, relief='sunken', height=1).pack(fill=tk.X, pady=5)

        # 自动投弹勾选框
        self.auto_space_enabled = tk.BooleanVar(value=False)
        auto_space_cb = tk.Checkbutton(
            self.main_frame, text="自动投弹",
            variable=self.auto_space_enabled, font=("Microsoft YaHei", 12),
            padx=10, pady=5
        )
        auto_space_cb.pack(anchor='w')

        self._auto_space_pressed = False

    def _press_space(self):
        SC_SPACE = 0x39
        KEYEVENTF_SCANCODE = 0x0008
        KEYEVENTF_KEYUP = 0x0002

        class KEYBDINPUT(ctypes.Structure):
            _fields_ = [
                ("wVk", ctypes.c_ushort),
                ("wScan", ctypes.c_ushort),
                ("dwFlags", ctypes.c_ulong),
                ("time", ctypes.c_ulong),
                ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
            ]

        class INPUT(ctypes.Structure):
            _fields_ = [
                ("type", ctypes.c_ulong),
                ("ki", KEYBDINPUT),
            ]

        extra = ctypes.c_ulong(0)
        extra_ptr = ctypes.pointer(extra)

        # 按键按下
        key_down = INPUT()
        key_down.type = 1
        key_down.ki = KEYBDINPUT(0, SC_SPACE, KEYEVENTF_SCANCODE, 0, extra_ptr)
        ctypes.windll.user32.SendInput(1, ctypes.byref(key_down), ctypes.sizeof(INPUT))

        time.sleep(0.05)

        # 按键释放
        key_up = INPUT()
        key_up.type = 1
        key_up.ki = KEYBDINPUT(0, SC_SPACE, KEYEVENTF_SCANCODE | KEYEVENTF_KEYUP, 0, extra_ptr)
        ctypes.windll.user32.SendInput(1, ctypes.byref(key_up), ctypes.sizeof(INPUT))

    def get_air_density(self, altitude):
        """使用实际高度（海拔高度）计算空气密度"""
        if altitude < 11000:
            T = 288.15 - 0.0065 * altitude
            p = 101325 * (T / 288.15) ** 5.25588
            rho = p / (287.058 * T)
            return rho
        return 0.3639

    # ===================== WT 8111 API 数据获取 =====================
    def fetch_telemetry(self):
        """
        从 War Thunder 8111 端口并行获取遥测数据
        - /state: 雷达高度 / 海拔高度 / 速度
        - /indicators: 备用速度（与 /state 并行请求）
        """
        state_result = [None]
        ind_result = [None]

        def fetch_state():
            try:
                resp = self.session.get(f"{WT_API_URL}/state", timeout=REQUEST_TIMEOUT)
                resp.raise_for_status()
                state_result[0] = resp.json()
            except Exception:
                pass

        def fetch_indicators():
            try:
                resp = self.session.get(f"{WT_API_URL}/indicators", timeout=REQUEST_TIMEOUT)
                resp.raise_for_status()
                ind_result[0] = resp.json()
            except Exception:
                pass

        t_state = threading.Thread(target=fetch_state)
        t_ind = threading.Thread(target=fetch_indicators)
        t_state.start()
        t_ind.start()
        t_state.join()
        t_ind.join()

        radar_height = 0.0
        altitude = 0.0
        speed = 0.0

        state_data = state_result[0]
        if state_data and state_data.get("valid"):
            h = state_data.get("H, m")
            if h is not None:
                altitude = float(h)
                radar_height = altitude - 30

            tas = state_data.get("TAS, km/h")
            if tas is not None:
                speed = float(tas)
            else:
                ias = state_data.get("IAS, km/h")
                if ias is not None:
                    speed = float(ias)

        if speed == 0.0:
            ind_data = ind_result[0]
            if ind_data and ind_data.get("valid"):
                ind_speed = ind_data.get("speed")
                if ind_speed is not None:
                    speed = float(ind_speed)

        return radar_height, altitude, speed

    def calculate_slant(self, radar_height, altitude, speed_kmh):
        """
        计算斜距
        radar_height: 雷达高度（离地高度）- 用于其他计算
        altitude: 实际高度（海拔高度）- 用于空气密度计算
        """
        if radar_height < 10 or speed_kmh < 10:
            return 0.0, 0.0

        v0 = speed_kmh / 3.6
        bomb = BOMB_PRESETS[self.current_bomb.get()]
        m = bomb["m"]
        S = bomb["S"]
        Cd = bomb["Cd"]
        g = G

        # 使用实际高度计算空气密度
        rho = self.get_air_density(altitude)

        dt = 0.01
        x, y = 0.0, radar_height  # 使用雷达高度作为初始垂直坐标
        vx, vy = v0, 0.0
        time_elapsed = 0.0  # 累计飞行时间
        iter_count = 0

        while y > 0:
            v = math.hypot(vx, vy)
            if v < 0.1:
                break

            f_drag = 0.5 * rho * Cd * S * v**2
            ax = -f_drag * vx / (v * m)
            ay = -g - f_drag * vy / (v * m)

            vx += ax * dt
            vy += ay * dt
            x += vx * dt
            y += vy * dt
            time_elapsed += dt
            iter_count += 1

            if iter_count % 50 == 0:
                time.sleep(0)

        slant = math.hypot(x, radar_height)  # 使用雷达高度计算斜距
        return slant, time_elapsed  # 返回斜距和落地时间

    def fetch_map_data(self):
        """
        从 War Thunder 8111 端口获取地图数据
        - /map_info.json: 地图范围，后台独立获取，不阻塞 map_obj 处理
        - /map_obj.json: 战术地图对象数组，每次都获取
        """
        now = time.time()
        need_map_info = (self.map_info_data is None
                         or (now - self._last_map_info_time) >= MAP_INFO_INTERVAL)

        obj_result = [None]

        def fetch_obj():
            try:
                resp = self.session.get(f"{WT_API_URL}/map_obj.json", timeout=REQUEST_TIMEOUT)
                resp.raise_for_status()
                obj_result[0] = resp.json()
            except Exception:
                pass

        # map_info 后台独立获取，不阻塞 map_obj
        if need_map_info and not self._map_info_fetching:
            self._map_info_fetching = True

            def fetch_info():
                try:
                    resp = self.session.get(f"{WT_API_URL}/map_info.json", timeout=REQUEST_TIMEOUT)
                    resp.raise_for_status()
                    data = resp.json()
                    if data and data.get("valid"):
                        self.map_info_data = data
                        self._last_map_info_time = time.time()
                except Exception:
                    pass
                finally:
                    self._map_info_fetching = False

            threading.Thread(target=fetch_info, daemon=True).start()

        t_obj = threading.Thread(target=fetch_obj)
        t_obj.start()
        t_obj.join()

        map_obj = obj_result[0]
        if not isinstance(map_obj, list):
            return

        player = None
        for obj in map_obj:
            if obj.get("icon") == "Player":
                player = obj
                break
        if player is None:
            return

        self.player_map_pos = {
            "x": player["x"], "y": player["y"],
            "dx": player.get("dx", 0), "dy": player.get("dy", 0)
        }

        bp_list = []
        for obj in map_obj:
            if obj.get("icon") == "bombing_point" or obj.get("type") == "bombing_point":
                bp_list.append(obj)

        self.bombing_points_data = []
        values = []
        for i, bp in enumerate(bp_list, 1):
            label = f"战区 {i}  ({bp['x']:.3f},{bp['y']:.3f})"
            self.bombing_points_data.append((label, bp))
            values.append(label)

        self.bp_combo['values'] = values

        current = self.current_bp.get()
        if current not in values:
            if values:
                self.current_bp.set(values[0])
            else:
                self.current_bp.set("选择战区")

    def on_bp_selected(self, event=None):
        """战区下拉列表选中事件"""
        pass

    def calculate_bp_slant(self):
        """
        根据当前选中的战区计算斜距（勾股定理）
        计算结果存入 self.bp_* 实例变量，供 UI 更新使用
        """
        if self.map_info_data is None or self.player_map_pos is None:
            self.bp_valid = False
            return

        map_min = self.map_info_data["map_min"]
        map_max = self.map_info_data["map_max"]
        map_size_x = map_max[0] - map_min[0]
        map_size_y = map_max[1] - map_min[1]

        # 查找当前选中的战区数据
        selected_label = self.current_bp.get()
        bp_data = None
        for label, bp in self.bombing_points_data:
            if label == selected_label:
                bp_data = bp
                break

        if bp_data is None:
            self.bp_valid = False
            return

        # 归一化坐标 -> 世界坐标
        px = map_min[0] + self.player_map_pos["x"] * map_size_x
        py = map_min[1] + self.player_map_pos["y"] * map_size_y
        bx = map_min[0] + bp_data["x"] * map_size_x
        by = map_min[1] + bp_data["y"] * map_size_y

        # 水平距离（勾股定理）
        dx = bx - px
        dy = by - py
        horizontal_dist = math.hypot(dx, dy)

        # 斜距（勾股定理: 水平距离 + 雷达高度）
        slant_3d = math.hypot(horizontal_dist, self.radar_height)

        # 方位角
        bearing_rad = math.atan2(dx, -dy)
        bearing_deg = (bearing_rad * 180.0 / math.pi + 360.0) % 360.0

        # 方位文字
        dirs = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]
        compass = dirs[round(bearing_deg / 45.0) % 8]

        self.bp_horizontal = horizontal_dist
        self.bp_slant = slant_3d
        self.bp_bearing = bearing_deg
        self.bp_compass = compass
        self.bp_valid = True

    def telemetry_loop(self):
        """遥测数据获取线程：独立高频获取高度/速度并计算"""
        while self.running:
            self.radar_height, self.altitude, self.speed = self.fetch_telemetry()
            self.slant, self.time_to_ground = self.calculate_slant(self.radar_height, self.altitude, self.speed)
            self.calculate_bp_slant()
            time.sleep(TELEMETRY_INTERVAL)

    def map_loop(self):
        """地图数据获取线程：独立低频获取玩家位置和战区"""
        while self.running:
            self.fetch_map_data()
            time.sleep(MAP_OBJECT_INTERVAL)

    def update_window(self):
        """UI 更新 - 使用 root.after() 在主线程安全更新"""
        self.update_values()
        self.root.after(int(UI_INTERVAL * 1000), self.update_window)

    def update_values(self):
        """仅更新数值标签，不更新固定文本"""
        self.lbl_bomb.config(text=f"[{self.current_bomb.get()}]")
        self.val_radar.config(text=f"{self.radar_height:.0f}m")
        self.val_altitude.config(text=f"{self.altitude:.0f}m")
        self.val_speed.config(text=f"{self.speed:.0f}km/h")
        self.val_slant.config(text=f"{self.slant:.0f}m")
        self.val_togo.config(text=f"{self.time_to_ground:.1f}s")

        # 计算投弹爪等效斜距：利用已有bp_horizontal数据 + 勾股定理
        if self.bp_valid and self.radar_height > 10:
            delay_horizontal = max(0.0, (self.speed / 3.6) * BOMB_RELEASE_DELAY)
            delayed_h = max(0.0, self.bp_horizontal - delay_horizontal)
            self.release_delay_slant = math.sqrt(delayed_h**2 + self.radar_height**2)
        else:
            self.release_delay_slant = 0.0
        self.val_release_delay.config(text=f"{self.release_delay_slant:.0f}m")

        if self.bp_valid:
            self.val_bp_horiz.config(text=f"{self.bp_horizontal:.0f}m")
            self.val_bp_slant.config(text=f"{self.bp_slant:.0f}m")
            self.val_bp_bearing.config(text=f"{self.bp_bearing:.1f}°({self.bp_compass})")
        else:
            self.val_bp_horiz.config(text="0m")
            self.val_bp_slant.config(text="0m")
            self.val_bp_bearing.config(text="0°")

        if self.auto_space_enabled.get() and self.bp_valid and self.slant > 0:
            if self.release_delay_slant >= self.slant:
                if not self._auto_space_pressed:
                    self._press_space()
                    self._auto_space_pressed = True
            else:
                self._auto_space_pressed = False
        else:
            self._auto_space_pressed = False

    def on_window_resize(self, event=None):
        # 防止在初始化时重复调用
        if hasattr(self, 'root') and event.widget == self.root:
            width = self.root.winfo_width()
            height = self.root.winfo_height()
            base_size = max(9, min(width//28, height//22))
            new_font = ("Microsoft YaHei", int(base_size))

            widgets = [
                self.lbl_bomb, self.val_radar, self.val_altitude, self.val_speed,
                self.val_slant, self.val_togo, self.val_release_delay,
                self.val_bp_horiz, self.val_bp_slant, self.val_bp_bearing
            ]
            for w in widgets:
                w.config(font=new_font)

    def start(self):
        threading.Thread(target=self.telemetry_loop, daemon=True).start()
        threading.Thread(target=self.map_loop, daemon=True).start()
        self.root.protocol("WM_DELETE_WINDOW", lambda: (setattr(self, 'running', False), self.root.destroy()))
        self.update_window()
        self.root.mainloop()

if __name__ == "__main__":
    BombCalculator().start()