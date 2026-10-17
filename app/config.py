"""
配置中心：统一读取 .env，把各模型服务定义成「主用 + 备用」列表。

设计意图：
- 所有 API Key 只从这里读，绝不散落在其他文件里。
- 「多模型容错」：调用时按列表顺序依次尝试，一个失败自动切下一个。
"""
import os
import sqlite3
from pathlib import Path

from dotenv import load_dotenv

# 加载项目根目录的 .env
BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


class ModelProvider:
    """单个模型服务的描述。"""

    def __init__(self, name: str, base_url: str, api_key: str, model: str,
                 reasoning: bool = False, timeout: int = 15,
                 user_agent: str = "", suppress_thinking: bool = None):
        self.name = name
        self.base_url = base_url
        self.api_key = api_key
        self.model = model
        # 该模型是否会返回 reasoning_content（思维链），会则生成时需特殊处理
        self.reasoning = reasoning
        self.timeout = timeout
        # 少数网关按 UA 指纹拦截：默认 SDK UA 会被判爬虫 → 403 / code 1010。
        # 需要时传一个浏览器 UA，留空表示用 SDK 默认值。
        self.user_agent = user_agent
        # 🔴 是否传 `enable_thinking=False` 关思维链。
        #   None（默认）：按 reasoning 决定——reasoning=True 就传，否则不传。
        #   False：明确不传（即使 reasoning=True）。给 NVIDIA 这类「不认
        #   enable_thinking 参数、传了直接 400」的平台用，靠 max_tokens 补偿兜思维链。
        #   True：明确传。
        self.suppress_thinking = suppress_thinking

    @property
    def available(self) -> bool:
        return bool(self.base_url and self.api_key)

    @property
    def should_suppress_thinking(self) -> bool:
        """是否应该传 enable_thinking=False。"""
        if self.suppress_thinking is not None:
            return self.suppress_thinking
        return self.reasoning


# 浏览器 UA：给「Cloudflare 前置的免费聚合网关」用，绕开按指纹的拦截。
BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


# ---------- 主生成模型列表（按优先级，第一个为默认主力） ----------
GENERATION_PROVIDERS = [
    # 🔴 2026-10-12：主力正式切到 qwen-plus（千问网关，非推理、~3s、中文 JSON 干净、稳定）。
    #   原 deepseek-v3.2 已从本网关下线（404），deepseek-v4.1-flash 仅作千问网关内备用。
    ModelProvider(
        "千问-plus", os.getenv("QIANWEN_BASE_URL"), os.getenv("QIANWEN_API_KEY"),
        os.getenv("QIANWEN_MODEL_MAIN", "qwen-plus"), reasoning=False, timeout=20,
    ),
    # 七牛（不同网关，第一道跨网关兜底）
    ModelProvider(
        "七牛-flash", os.getenv("QINIU_BASE_URL"), os.getenv("QINIU_API_KEY"),
        os.getenv("QINIU_MODEL", "deepseek/deepseek-v4.1-flash"), reasoning=True,
    ),
    # 121628（霸气公益）：🔴 2026-10-12 gemma-26b-a4b-it-free 实测返回空正文（软死链），
    #   换 deepseek-v4-flash-free（推理模型、~4s、干净 JSON）。该站 Cloudflare 前置，必须带浏览器 UA。
    #   网关忽略 enable_thinking=False 参数（不 400），仍产出思维链；reasoning=True 做 max_tokens×1.6 补偿即可。
    ModelProvider(
        "121628-free", os.getenv("A121628_BASE_URL"), os.getenv("A121628_API_KEY"),
        os.getenv("A121628_MODEL", "deepseek-v4-flash-free"),
        user_agent=BROWSER_UA, reasoning=True,
    ),
    # vsllm.cc：🔴 2026-10-12 deepseek-v4-flash 已在本网关下线（503 model_not_found），
    #   换 glm-4.7-flash-free（推理模型、~7s、干净 JSON）。该网关对 enable_thinking 参数会卡死/超时，
    #   故 suppress_thinking=False：不传关思考参数，只靠 max_tokens 补偿兜住思维链。
    ModelProvider(
        "vsllm", os.getenv("VSLLM_BASE_URL"), os.getenv("VSLLM_API_KEY"),
        os.getenv("VSLLM_MODEL", "glm-4.7-flash-free"), reasoning=True,
        suppress_thinking=False, timeout=20,
    ),
    # 999554：🔴 2026-10-12 平台唯一模型 tierflow 实测 503 model_not_found，整站对当前 key 已失效。
    #   保留条目观察（按用户要求不删）；调用会快速失败（~400ms 503），不阻塞切换；建议日后移除。
    ModelProvider(
        "999554", os.getenv("NEWAPI_BASE_URL"), os.getenv("NEWAPI_API_KEY"),
        os.getenv("NEWAPI_MODEL", "DeepSeek-V4-Flash[free]"), timeout=30,
        reasoning=True,
    ),
    # 2026-10-11 新增：freeapi.site 免费聚合，作生成兜底。
    # space-bunny 实测：非推理、3.6s、返回干净中文 JSON 卡片，稳定。
    ModelProvider(
        "freeapi", os.getenv("FREEAPI_BASE_URL"), os.getenv("FREEAPI_API_KEY"),
        os.getenv("FREEAPI_MODEL", "space-bunny"), timeout=30,
    ),
    # 2026-10-02 新增：NVIDIA NIM（英伟达官方），深兜底。
    # deepseek-v4.1-flash 从香港服务器可用（7.5~12s），需 30s 超时。
    # 🔴 该模型是推理模型（会产 reasoning_content），必须 reasoning=True
    #    以启用 max_tokens×1.6 补偿（思维链吃预算）。
    # 🔴 但 NVIDIA 不认 `enable_thinking` 参数，传了直接 400（Unsupported
    #    parameter）。故 suppress_thinking=False：不传关思考参数，只靠补偿兜住。
    ModelProvider(
        "NVIDIA", os.getenv("NVIDIA_BASE_URL"), os.getenv("NVIDIA_API_KEY"),
        os.getenv("NVIDIA_MODEL", "deepseek-ai/deepseek-v4.1-flash"), timeout=30,
        reasoning=True, suppress_thinking=False,
    ),
    # 2026-10-02 新增：OpenRouter（免费模型），最深兜底。
    # nemotron-3-super-120b:free 能返回正常中文但 ~27s 偏慢，仅作最后兜底。
    # 🔴 nemotron 同样是推理模型，必须 reasoning=True 关思考，否则空正文。
    ModelProvider(
        "OpenRouter", os.getenv("OPENROUTER_BASE_URL"), os.getenv("OPENROUTER_API_KEY"),
        os.getenv("OPENROUTER_MODEL", "nvidia/nemotron-3-super-120b-a12b:free"), timeout=45,
        reasoning=True,
    ),
    # 2026-10-10 新增：37.gay 免费聚合站（new-api），最末兜底。
    # deepseek-v4-flash-free 实测：免费、非推理（reasoning_content=null）、
    #   finish_reason=stop、能干净输出卡片 JSON，稳定。用 key sk-zlJ4...（能列免费模型）。
    # 🔴 旧 key sk-HuaG... 只列收费模型（claude/gemini/grok），余额¥0.05，勿用。
    ModelProvider(
        "37gay", os.getenv("G37_BASE_URL"), os.getenv("G37_API_KEY"),
        os.getenv("G37_MODEL", "deepseek-v4-flash-free"), timeout=30,
    ),
    # 千问网关内备用（仅当千问网关本身健康时兜）：v4.1f 与 pro。
    ModelProvider(
        "千问-v4.1f", os.getenv("QIANWEN_BASE_URL"), os.getenv("QIANWEN_API_KEY"),
        os.getenv("QIANWEN_MODEL_ALT", "deepseek-v4.1-flash"), reasoning=True, timeout=20,
    ),
    ModelProvider(
        "千问-pro", os.getenv("QIANWEN_BASE_URL"), os.getenv("QIANWEN_API_KEY"),
        os.getenv("QIANWEN_MODEL", "deepseek-v4-pro-0813"), reasoning=True, timeout=20,
    ),
]

# ---------- 质检模型列表（用小模型，便宜，15s 超时快速响应） ----------
QUALITY_PROVIDERS = [
    ModelProvider(
        "智谱-air", os.getenv("ZHIPU_BASE_URL"), os.getenv("ZHIPU_API_KEY"),
        os.getenv("ZHIPU_MODEL", "glm-4.5-air"), reasoning=True, timeout=15,
    ),
    # 🔴 2026-10-12：spark-x2.5-4b 是思维链模型，默认会吐 reasoning_content 并吃掉
    #    max_tokens 预算 → finish_reason=length、正文被截断为空（线上曾报「仅有思维链」）。
    #    设 reasoning=True：1) max_tokens×1.6 补偿；2) 传 enable_thinking=False
    #    （实测讯飞接受并真正抑制思考，1.1s 干净返回）。二者合力修复「空正文」红。
    ModelProvider(
        "讯飞星火", os.getenv("SPARK_BASE_URL"), os.getenv("SPARK_API_KEY"),
        os.getenv("SPARK_MODEL", "spark-x2.5-4b"), timeout=20, reasoning=True,
    ),
    # 2026-10-11 新增：vsllm.cc 公共 GLM 通道（新 key），质检深兜底。
    # 🔴 实测：模型名是 glm-4.7-flash 不是 glm-4.7-flash-free（free 后缀会
    #    model_not_found）。该模型带思维链（reasoning_content 176 tokens、
    #    正文 4 tokens、约 6.7s），必须 reasoning=True 做 max_tokens 补偿。
    #    网关是 new-api，enable_thinking=False 透传/忽略，不会 400。
    ModelProvider(
        "vsllm-glm", os.getenv("VSLGLM_BASE_URL"), os.getenv("VSLGLM_API_KEY"),
        os.getenv("VSLGLM_MODEL", "glm-4.7-flash"), reasoning=True, timeout=20,
    ),
]


def mock_mode() -> bool:
    """是否启用模拟模式（无可用 key 时兜底，跑通流程不花钱）。"""
    return os.getenv("MOCK_MODE", "false").lower() == "true"


def database_path() -> str:
    return os.getenv("DATABASE_PATH", "./data/app.db")


# ============ SQLite 连接统一出口（B-02：治 database is locked） ============
#
# 修复前各模块自己 sqlite3.connect：有的没 timeout（默认 5s）、有的 10s，
# 全仓没有任何一处设 WAL / busy_timeout。2 核小机上「写 + 读 + 备份」
# 并发时 rollback journal 直接让写方撞 locked。
#
# 三条 PRAGMA 的分工：
#   journal_mode=WAL   —— 读写不再互斥。该设置持久化在数据库文件里，
#                         enable_wal() 设一次即可，这里不重复刷。
#   busy_timeout=10000 —— 撞锁时等 10s 而不是立刻抛 locked。
#   synchronous=NORMAL —— WAL 模式下安全且更快（默认 FULL 每次写都 fsync）。
def connect_db() -> sqlite3.Connection:
    """全应用唯一的业务库连接工厂，返回 Row 工厂的连接。"""
    db_path = Path(database_path())
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def enable_wal() -> str:
    """启动时调用一次：把业务库切到 WAL。返回最终 journal_mode。

    WAL 是数据库文件级持久设置，设过之后重启仍保持；这里仍然每次启动
    都执行一遍，是因为 data/ 被换成全新空库（迁移/灾备）时能自动补上，
    PRAGMA 对已是 WAL 的库执行是廉价的 no-op。
    """
    db_path = Path(database_path())
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10)
    try:
        mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        # WAL 帧累积到 1000 页自动 checkpoint，避免 -wal 文件无限长大
        conn.execute("PRAGMA wal_autocheckpoint=1000")
        conn.commit()
        return str(mode).lower()
    finally:
        conn.close()


def site_base_url() -> str:
    """站点对外可访问的基础地址（用于支付回调 notify_url / return_url）。"""
    return os.getenv("SITE_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
