"""GuardianController — 安全监控引擎控制器。

与入口（main.py）、日志配置（logging_setup.py）、桌面启动器（desktop_launcher.py）
分离：本模块只负责监控模块装配、状态聚合、定时扫描与 LLM 客户端生命周期。
"""
from __future__ import annotations

import logging
import sys
import threading
import time
from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from agent.config import AgentConfig  # noqa: E402
from agent.providers import PROVIDERS  # noqa: E402

from .ai_status import AIStatusTracker  # noqa: E402
from .firewall_checker import FirewallChecker  # noqa: E402
from .llm_client import MultiLLMClient, Provider  # noqa: E402
from .logging_setup import setup_logging  # noqa: E402
from .network_monitor import NetworkMonitor  # noqa: E402
from .process_monitor import ProcessMonitor  # noqa: E402
from .security_monitor import SecurityMonitor  # noqa: E402


class GuardianController:
    """安全管家主控制器"""

    def __init__(self, config_path: str = None):
        self._config_path = Path(config_path) if config_path else Path(__file__).parent / 'config.yaml'
        self.config = self._load_config(config_path)
        self.logger = setup_logging(self.config)
        self.running = False
        self.state_lock = threading.Lock()

        # 全局状态 (供桌面 GUI / 系统托盘读取)
        self.state = {
            'ai_status': 'idle',
            'ai_task': '',
            'ai_progress': 0,
            'sec_level': 'safe',
            'threat_count': 0,
            'blocked_count': 0,
            'last_threat': '',
            'active_connections': 0,
            'suspicious_ips': 0,
            'net_status': 'normal',
            'firewall_on': True,
            'defender_on': True,
            'cpu_usage': 0,
            'mem_usage': 0,
            'uptime': 0,
            'messages': [],
        }

        # 初始化模块
        self.ai_tracker = AIStatusTracker(self.config.get('ai', {}), self.logger)
        self.security = SecurityMonitor(self.config.get('security', {}), self.logger)
        self.network = NetworkMonitor(self.config.get('security', {}).get('network', {}), self.logger)
        self.process = ProcessMonitor(self.config.get('security', {}).get('process', {}), self.logger)
        self.firewall = FirewallChecker(self.config.get('security', {}).get('firewall', {}), self.logger)

        # LLM 客户端 (多模型支持)
        self.llm = self._init_llm_client()
        self.logger.info(f"🤖 LLM: {self.llm.available_count} 个模型可用")

    def _load_config(self, config_path: str = None) -> dict:
        """加载配置文件；缺失/为空/YAML 错误时退回代码内默认值。"""
        if config_path is None:
            config_path = Path(__file__).parent / 'config.yaml'
        try:
            with open(config_path, 'r', encoding='utf-8') as f:
                cfg = yaml.safe_load(f) or {}
        except FileNotFoundError:
            cfg = {}
        except (OSError, yaml.YAMLError) as e:
            logging.getLogger('Guardian').warning("配置文件读取失败(%s)，使用默认配置", e)
            cfg = {}
        if not isinstance(cfg, dict):
            cfg = {}
        defaults = {
            'security': {
                'scan_interval': 5,
                'network': {},
                'process': {'cpu_threshold': 80, 'mem_threshold': 80},
                'firewall': {},
            },
            'ai': {'enabled': True, 'heartbeat_interval': 2},
            'llm': {'enabled': True},
            'logging': {
                'level': 'INFO', 'file': 'guardian.log',
                'max_size_mb': 10, 'backup_count': 3,
            },
        }
        for key, value in defaults.items():
            if not isinstance(cfg.get(key), dict):
                cfg[key] = value
        return cfg

    def _init_llm_client(self) -> MultiLLMClient:
        """初始化多模型 LLM 客户端 (使用 agent/llm.py 的 LLMRouter)"""
        llm_cfg = self.config.get('llm', {})
        if not llm_cfg.get('enabled', True):
            self.logger.info("LLM 功能已禁用")
            return MultiLLMClient([], self.logger)

        # 使用 AgentConfig 解析配置 (支持 ${ENV_VAR} 解析)
        config_path = getattr(self, '_config_path', None) or (Path(__file__).parent / 'config.yaml')
        try:
            agent_cfg = AgentConfig.from_config_file(str(config_path))
        except Exception as e:
            self.logger.warning(f"AgentConfig 解析失败: {e}，回退到手动模式")
            agent_cfg = None

        client = MultiLLMClient([], self.logger)

        if agent_cfg and agent_cfg.providers:
            # 从 AgentConfig 直接注入已配置的 providers
            if __package__:
                from .llm_client import LLMConfig as LLCfg
            else:
                from llm_client import LLMConfig as LLCfg

            # 保留供应商身份，而不是一律标成 CUSTOM —— 界面上要显示用的哪家
            by_name = {name: Provider(name) for name in PROVIDERS}
            for p in agent_cfg.providers:
                client.add_provider(LLCfg(
                    provider=by_name.get(p.name, Provider.CUSTOM),
                    api_key=p.api_key,
                    model=p.model,
                    base_url=p.base_url,
                    max_tokens=p.max_tokens,
                    temperature=p.temperature,
                    timeout=p.timeout,
                ))
        else:
            # 回退: 手动从 config 构建（仅 DeepSeek 预设）
            ds_cfg = llm_cfg.get('deepseek', {})
            if ds_cfg.get('enabled') and ds_cfg.get('api_key', '').startswith('sk-'):
                client.add_from_preset(ds_cfg.get('model', 'deepseek-chat'), ds_cfg['api_key'])

        if client.available_count == 0:
            self.logger.warning("⚠️  未配置任何 LLM API Key（可在界面「设置」中配置）")

        return client

    def reload_llm(self) -> int:
        """重新读取配置文件并重建 LLM 客户端（界面保存 API Key 后热生效）。"""
        self.config = self._load_config(str(self._config_path))
        self.llm = self._init_llm_client()
        count = int(self.llm.available_count or 0)
        if count > 0:
            self.set_ai_activity('idle', '')
        else:
            with self.state_lock:
                self.state['ai_status'] = 'unconfigured'
                self.state['ai_task'] = ''
                self.state['ai_progress'] = 0
        return count

    def start_monitors(self):
        """启动所有监控后台线程 (桌面端由 main/run_gui 调用)。"""
        self.logger.info("=" * 50)
        self.logger.info("  🛡️  AI 网络安全管家启动中...")
        self.logger.info("=" * 50)
        self.running = True

        # ---- 启动前自审计 — 先保证自己没被篡改，再保护别人 ----
        self._run_startup_integrity_check()

        # 启动安全扫描线程
        self._start_thread(self._scan_loop, "SecurityScanner")

        # 启动 AI 状态追踪
        if self.config.get('ai', {}).get('enabled', True):
            self._start_thread(self._ai_status_loop, "AIStatusTracker")

        self.logger.info("✅ 所有模块启动完成")

    def stop(self):
        """停止所有模块"""
        self.running = False
        self.logger.info("正在关闭所有模块...")
        self.logger.info("👋 AI 网络安全管家已关闭")

    def _start_thread(self, target, name):
        """启动守护线程"""
        t = threading.Thread(target=target, name=name, daemon=True)
        t.start()
        return t

    # 扫描循环

    def _scan_loop(self):
        """主扫描循环"""
        interval = self.config.get('security', {}).get('scan_interval', 5)

        while self.running:
            try:
                # 收集所有安全数据
                threats = []
                messages = []

                # 1. 网络安全扫描
                net_result = self.network.scan()
                suspicious_ips = net_result.get('suspicious_ips', 0)
                active_conns = net_result.get('active_connections', 0)
                net_status = net_result.get('status', 'normal')

                if net_status == 'under_attack':
                    threats.append(f"🚨 网络攻击检测! 可疑IP: {suspicious_ips}")
                    messages.append(f"检测到 {suspicious_ips} 个可疑IP连接")
                elif net_status == 'suspicious':
                    messages.append(f"网络异常: {suspicious_ips} 个可疑连接")

                # 2. 进程安全扫描
                proc_result = self.process.scan()
                suspicious_procs = proc_result.get('suspicious_count', 0)

                if suspicious_procs > 0:
                    proc_names = proc_result.get('suspicious_names', [])
                    threats.append(f"⚠️ 检测到 {suspicious_procs} 个可疑进程: {', '.join(proc_names[:3])}")
                    messages.append(f"可疑进程: {', '.join(proc_names[:3])}")

                # 高内存进程（ProcessMonitor.mem_threshold 此前是个哑配置）
                high_mem = proc_result.get('high_mem_count', 0)
                if high_mem > 0:
                    mem_names = [d['name'] for d in
                                 proc_result.get('high_mem_details', [])[:3]]
                    messages.append(f"高内存进程 {high_mem} 个: {', '.join(mem_names)}")

                # 3. 防火墙检查 (每30秒)
                fw_result = self.firewall.check()
                firewall_on = fw_result.get('firewall_on', True)
                defender_on = fw_result.get('defender_on', True)

                if not firewall_on:
                    threats.append("🔴 防火墙已关闭!")
                    messages.append("警告: Windows 防火墙未启用")
                if not defender_on:
                    threats.append("🔴 Windows Defender 已关闭!")
                    messages.append("警告: 杀毒软件未运行")

                # 4. Windows 安全事件日志 (EventLog)
                #
                # SecurityMonitor 此前一直在 __init__ 里被实例化却**从不调用** ——
                # 这一段是它第一次真正进入主链路。读事件日志比其它检查重得多，
                # 不能跟着 5s 的主循环跑，因此单独节流到 60s 一次。
                now_ts = time.time()
                if now_ts - getattr(self, '_last_sec_log_check', 0) >= 60:
                    self._last_sec_log_check = now_ts
                    try:
                        sec = self.security.get_summary()
                    except Exception as e:
                        self.logger.debug(f"安全事件读取跳过: {e}")
                        sec = {}
                    failed_logins = sec.get('failed_logins', 0)
                    new_users = sec.get('new_users', 0)
                    if failed_logins > 0:
                        messages.append(f"安全日志: 登录失败 {failed_logins} 次")
                    if failed_logins > 5:
                        threats.append(f"🚨 大量登录失败 ({failed_logins} 次)")
                    if new_users > 0:
                        threats.append(f"🚨 检测到新增用户账户 ({new_users} 个)")

                # 5. 系统资源
                import psutil
                cpu_percent = psutil.cpu_percent(interval=1)
                mem_percent = psutil.virtual_memory().percent

                if cpu_percent > self.config.get('security', {}).get('process', {}).get('cpu_threshold', 80):
                    messages.append(f"CPU 使用率过高: {cpu_percent:.1f}%")
                if mem_percent > self.config.get('security', {}).get('process', {}).get('mem_threshold', 80):
                    messages.append(f"内存使用率过高: {mem_percent:.1f}%")

                # 计算安全等级
                sec_level = self._calculate_security_level(
                    threats, suspicious_ips, suspicious_procs, firewall_on, defender_on
                )

                # 更新全局状态
                with self.state_lock:
                    self.state.update({
                        'sec_level': sec_level,
                        'threat_count': len(threats),
                        'blocked_count': fw_result.get('blocked_count', 0),
                        'last_threat': threats[-1] if threats else '',
                        'active_connections': active_conns,
                        'suspicious_ips': suspicious_ips,
                        'net_status': net_status,
                        'firewall_on': firewall_on,
                        'defender_on': defender_on,
                        'cpu_usage': cpu_percent,
                        'mem_usage': mem_percent,
                        'uptime': int(time.time() - psutil.boot_time()),
                        'messages': messages[-5:],  # 最多 5 条
                    })

                # LLM 安全分析 (有威胁时，仅记录日志)
                if sec_level in ('warning', 'danger') and self.llm.available_count > 0:
                    try:
                        with self.state_lock:
                            state_copy = self.state.copy()
                        llm_analysis = self.llm.analyze_security_event(state_copy)
                        if llm_analysis:
                            self.logger.info(f"🧠 LLM分析: {llm_analysis}")
                    except Exception as e:
                        self.logger.debug(f"LLM 安全分析失败: {e}")

                # 如果是危险状态，额外记录告警
                if sec_level == 'danger':
                    self.logger.warning(
                        f"🚨 安全威胁: {threats[-1] if threats else '未知威胁'}"
                    )

            except Exception as e:
                self.logger.error(f"扫描异常: {e}", exc_info=True)

            # 休眠到下次扫描
            for _ in range(interval):
                if not self.running:
                    break
                time.sleep(1)

    def set_ai_activity(self, status: str, task: str = '', progress: int = 0):
        """由 Agent 会话显式更新 AI 工作状态（working / idle）。"""
        try:
            self.ai_tracker.set_activity(status, task, progress)
        except Exception as e:  # noqa: BLE001
            self.logger.debug(f"AI 状态写入失败: {e}")
        with self.state_lock:
            self.state['ai_status'] = status or 'idle'
            self.state['ai_task'] = task or ''
            self.state['ai_progress'] = int(progress or 0)

    def _ai_status_loop(self):
        """AI 状态追踪循环。未配置 LLM 时显示 unconfigured，而不是误报工作中。"""
        interval = self.config.get('ai', {}).get('heartbeat_interval', 2)

        while self.running:
            try:
                status = self.ai_tracker.get_status()
                llm_ready = int(getattr(self.llm, 'available_count', 0) or 0) > 0
                ai_status = status.get('status', 'idle') if llm_ready else 'unconfigured'

                with self.state_lock:
                    self.state['ai_status'] = ai_status
                    self.state['ai_task'] = status.get('task', '')
                    self.state['ai_progress'] = status.get('progress', 0)
            except Exception as e:
                self.logger.debug(f"AI 状态获取失败: {e}")

            for _ in range(interval):
                if not self.running:
                    break
                time.sleep(1)

    def _calculate_security_level(self, threats, suspicious_ips, suspicious_procs, firewall_on, defender_on):
        """综合计算安全等级"""
        if not firewall_on or not defender_on:
            return 'danger'
        if len(threats) >= 3 or suspicious_ips >= 5:
            return 'danger'
        if len(threats) >= 1 or suspicious_ips >= 2 or suspicious_procs >= 1:
            return 'warning'
        return 'safe'

    def _run_startup_integrity_check(self):
        """
        启动前快速自审计 — 确保 Guardian 自身未被篡改。
        只执行关键检查 (~1s)，不影响启动速度。
        发现问题时记录严重警告但不阻止启动（用户可能正在调试）。
        """
        try:
            from agent.self_audit import SelfAuditor
            auditor = SelfAuditor()
            result = auditor.quick_check()

            if result["ok"]:
                self.logger.info("🔒 启动自检通过 — 系统完整性已确认")
            else:
                issues = result.get("issues", [])
                critical = [i for i in issues if i.get("severity") == "CRITICAL"]
                high = [i for i in issues if i.get("severity") == "HIGH"]

                self.logger.warning("=" * 50)
                self.logger.warning("⚠️  启动自检发现问题!")
                self.logger.warning(f"   CRITICAL: {len(critical)}  HIGH: {len(high)}")
                for issue in critical[:5]:
                    self.logger.warning(f"   🔴 {issue.get('issue', str(issue))}")
                for issue in high[:5]:
                    self.logger.warning(f"   🟡 {issue.get('issue', str(issue))}")
                self.logger.warning("")
                self.logger.warning("💡 运行完整审计: python agent/self_audit.py --full")
                if critical:
                    self.logger.warning("🚨 检测到严重问题! 建议:")
                    self.logger.warning("   1. 运行 git diff 检查代码变更")
                    self.logger.warning("   2. 运行 pip list 检查可疑包")
                    self.logger.warning("   3. 如 API Key 泄露，立即重置!")
                self.logger.warning("=" * 50)

        except ImportError as e:
            self.logger.debug("自审计模块不可用: %s", e)
        except Exception as e:
            self.logger.warning("启动自检执行失败: %s", e)

    # 提供给 GUI 的接口
    def get_state(self) -> dict:
        with self.state_lock:
            return self.state.copy()

    def get_logs(self, lines: int = 50) -> list:
        log_file = self.config.get('logging', {}).get('file', 'guardian.log')
        try:
            with open(log_file, 'r', encoding='utf-8') as f:
                all_lines = f.readlines()
                return all_lines[-lines:]
        except FileNotFoundError:
            return []


# 入口
def check_admin_privileges(logger):
    """检查是否以管理员权限运行"""
    import ctypes
    try:
        is_admin = ctypes.windll.shell32.IsUserAnAdmin()
    except Exception:
        is_admin = False

    if not is_admin:
        logger.warning("=" * 50)
        logger.warning("⚠️  未以管理员身份运行!")
        logger.warning("以下功能将受限:")
        logger.warning("  - 安全事件日志读取")
        logger.warning("  - Windows Defender 详细信息")
        logger.warning("  - 进程终止操作")
        logger.warning("  - 防火墙规则修改")
        logger.warning("  - 部分网络连接信息")
        logger.warning("")
        logger.warning("💡 右键启动程序 → \"以管理员身份运行\" 获取完整功能")
        logger.warning("=" * 50)


def startup_lockdown_check(config: dict) -> list:
    """启动熔断：配置开启时，自检发现 CRITICAL 问题就拒绝启动。

    返回致命问题列表；空列表 = 可以继续启动。

    默认**关闭**（`agent.lockdown_on_critical`）。不开的时候直接返回，不会额外
    跑一次自检 —— 常规告警由 `_run_startup_integrity_check` 负责，那条路径
    只提示、不阻止启动（用户可能正在调试）。

    「熔断」这个词以前只出现在 README 里，代码里没有任何实现。现在是真实的了。
    """
    try:
        if not (config.get('agent') or {}).get('lockdown_on_critical', False):
            return []
    except AttributeError:
        return []

    try:
        from agent.self_audit import SelfAuditor
    except ImportError:
        return []

    try:
        result = SelfAuditor().quick_check()
    except Exception:
        return []   # 自检本身跑不起来，不该成为拒绝启动的理由

    return [i for i in result.get("issues", []) if i.get("severity") == "CRITICAL"]
