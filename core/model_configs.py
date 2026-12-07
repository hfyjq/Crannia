"""模型的「配置条目」账本 —— 用户自己建"用什么模型"。

一句话：把"用什么模型"从 `config.yaml` 的 `models:` 段 + 一份硬编码目录
（`creators/models.json`），改成用户自己建的「配置条目」——
配置名称 / 模型名 / 请求地址 / api 四样，按 12 张大类卡片分组。

动机：① 模型列表要跟着上游持续更新，硬编码那份一改就过时；
② 中转站填不进来 —— 用户没法给自己的代理地址配一个模型名。

## 这一层只做「建得出来、存得下、读得回、判得准」

它是纯数据 + 纯判据：不建 provider 实例、不联网、不进事件流。
「配置条目 → 能跑的 provider 实例」是同一模块的 `provider_for()`。

## 八条判据（每条都指得出出处）

1. 每卡至多 10 条 —— 每个大类卡片各 10 条，不是全局 10 条。
   超了拒，不静默丢（静默少一条 = 让用户以为建成了）。
2. 四样各一份 —— 一条配置只有一个地址 / 一个 api / 一个模型名。
   不支持"一条挂多个地址"。
3. 大类隐含协议 —— `claude` 卡 = Anthropic 协议，**其余（含「其他」）=
   OpenAI 兼容**，没有单独的"协议"字段。
   若某个服务两种协议都不沾，今天没有落点。
4. 存储是一份文件（2026-11-19 放宽：账本与 `api` 同文件，用户能手改）。
   但内存层仍分离 —— 条目出本模块时不带 `api`，导出与界面在结构上
   拿不到明文；明文只有 `api_for` 一个出口，其余读取者拿 `masked()`
   （`has_api` + 尾 4 位）。代价：整份复制那个文件 = 带着密钥走。
5. 超限拒、不截断（截断改的是用户起的名）。
6. id 是铸出来的（`m` + 8 位十六进制），不是会话键 ——
   `/clear` 会复用会话键。
7. 判据全是纯函数，建/改两条路共用同一套 —— 两处各判一次就是"会各自漂"
   的形状。端点与界面都不重判。
8. 一处定义：卡片的 id / 显示名 / 对应的 provider 目录只在这张表里写一遍
   （`CARDS`），界面从 `/api/model-configs` 拿，不自己再抄一份。

`/clear` 不清它 —— 配置条目不是会话态（同 `groups`：清一段对话
不该把用户配好的模型也清掉）。登记在 `core/state_registry.py` 的
`PROCESS_SHARED` 那一列。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
import uuid
from pathlib import Path

# ----------------------------------------------------------------------
# 落点
# ----------------------------------------------------------------------

#: 单文件存储：账本 + 每条的 `api` 同一份，用户能手改。
#: 它同时要进 `core/security.py::DEFAULT_FORBIDDEN_PATHS` —— 否则模型
#: 读得到自己的 key（兜底那一档翻成 `READ_ONLY` 之后，那份清单就是
#: "读不到"的唯一依据）。
LEDGER_PATH = Path("data/runtime/model_configs.json")

#: 老形状的凭据文件（单文件之前那份）。只用于迁移读取 ——
#: `load()` 把它并进单文件后删掉；第二处明文不许留着。
CREDS_PATH = Path("data/runtime/provider_credentials.json")


# ----------------------------------------------------------------------
# 12 张大类卡片（判据 8：只此一处）
# ----------------------------------------------------------------------
#
# 元组 = (卡片 id, 显示名, 对应的 provider 目录)
#
# 卡表：模型厂商、平台与本地端点各有一张；「其他」只承接用户自建的中转站。
CARDS: tuple[tuple[str, str, str], ...] = (
    ("gpt",        "GPT",      "openai"),
    ("claude",     "Claude",   "anthropic"),
    ("deepseek",   "Deepseek", "deepseek"),
    ("qwen",       "Qwen",     "qwen"),
    ("glm",        "GLM",      "zhipu"),
    ("kimi",       "Kimi",     "moonshot"),
    ("gemini",     "Gemini",   "gemini"),
    ("grok",       "Grok",     "grok"),
    ("minimax",    "Minimax",  "minimax"),
    ("volcengine", "火山引擎",  "volcengine"),
    ("hunyuan",    "腾讯混元",  "hunyuan"),
    ("mimo",       "MiMo",     "mimo"),
    ("longcat",    "LongCat",  "longcat"),
    ("stepfun",    "StepFun",  "stepfun"),
    ("mistral",    "Mistral",  "mistral"),
    ("azure",      "Azure",    "azure"),
    ("openrouter", "OpenRouter", "openrouter"),
    ("siliconflow", "SiliconFlow", "siliconflow"),
    ("lmstudio",   "LM Studio", "lmstudio"),
    ("together",   "Together", "together"),
    ("deepinfra",  "DeepInfra", "deepinfra"),
    #: `ollama`（本地）。
    #:   它不是新机制：本地模型就是一个指向本机、且不要 key 的
    #:   OpenAI 兼容端点（`providers/ollama/manifest.yaml` 早就是
    #:   `openai_compat` + `http://localhost:11434/v1`）。
    #:   它等价于在普通页面里填了一个 localhost 地址 —— 没有单独的机制。
    ("ollama",     "本地",     "ollama"),
    ("other",      "其他",      "openai"),
)

CARD_IDS: tuple[str, ...] = tuple(c[0] for c in CARDS)
CARD_LABEL: dict[str, str] = {c[0]: c[1] for c in CARDS}
CARD_PROVIDER: dict[str, str] = {c[0]: c[2] for c in CARDS}

# ----------------------------------------------------------------------
# 同一家厂商的不同计费方式
# ----------------------------------------------------------------------
#
# 一张卡 = 一个厂商；同一个厂商可能同时卖按量 API 与编程套餐。
# 两者的 Key 与地址都不通用：套餐 Key 打到按量地址上会回
# "余额不足"，看起来像配置填错。所以「走哪条」必须是条目自己的一格，
# 而不是靠用户改地址去猜。
#
# 元组里每项：
#   id        条目里存的稳定标识（空串 = 这张卡的默认通道）
#   label     界面上显示的名字
#   provider  实际实例化的 `providers/` 目录
#   base_url  这条通道的默认地址
#   model     这条通道的默认模型名（地址与模型的占位符都跟着它走）
#   hint      地址那一格的说明（两种地址的结尾规则不同，写清楚）
#   note      只在需要提醒时出现（Key 不通用 / 使用范围）
#
# 没列在这里的卡只有一条通道（`CARD_PROVIDER` 的目录 + manifest 默认值）。
# 这里只登记确实换了地址的套餐 —— 同一个地址、只是 Key 不同的（如 MiniMax）
# 不占一格：多一个只有标签不同的模式，用户反而要多想一次。
CARD_MODES: dict[str, tuple[dict, ...]] = {
    "stepfun": (
        {"id": "api", "label": "按量", "provider": "stepfun",
         "base_url": "https://api.stepfun.com/v1", "model": "step-5-preview",
         "hint": "OpenAI 兼容，以 /v1 结尾", "note": ""},
        {"id": "plan", "label": "套餐", "provider": "stepfun",
         "base_url": "https://api.stepfun.com/step_plan/v1", "model": "step-5-preview",
         "hint": "OpenAI 兼容，以 /step_plan/v1 结尾",
         "note": "套餐 Key 与按量 Key 不通用"},
    ),
    "glm": (
        {"id": "api", "label": "按量", "provider": "zhipu",
         "base_url": "https://open.bigmodel.cn/api/paas/v4", "model": "glm-4.5-flash",
         "hint": "OpenAI 兼容，以 /api/paas/v4 结尾", "note": ""},
        {"id": "plan", "label": "套餐", "provider": "zhipu",
         "base_url": "https://open.bigmodel.cn/api/coding/paas/v4", "model": "GLM-5.4",
         "hint": "OpenAI 兼容，以 /api/coding/paas/v4 结尾",
         "note": "套餐 Key 只能走 coding 地址"},
    ),
    "qwen": (
        {"id": "api", "label": "按量", "provider": "qwen",
         "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
         "model": "Qwen3.7-PLUS",
         "hint": "OpenAI 兼容，以 /compatible-mode/v1 结尾", "note": ""},
        {"id": "plan", "label": "套餐", "provider": "qwen",
         "base_url": "https://coding.dashscope.aliyuncs.com/v1", "model": "qwen3.7-plus",
         "hint": "OpenAI 兼容，以 /v1 结尾", "note": "套餐 Key 以 sk-sp- 开头"},
    ),
    "volcengine": (
        {"id": "api", "label": "按量", "provider": "volcengine",
         "base_url": "https://ark.cn-beijing.volces.com/api/v3", "model": "deepseek-v3",
         "hint": "OpenAI 兼容，以 /api/v3 结尾", "note": ""},
        {"id": "plan", "label": "套餐", "provider": "volcengine",
         "base_url": "https://ark.cn-beijing.volces.com/api/coding/v3",
         "model": "ark-code-latest",
         "hint": "OpenAI 兼容，以 /api/coding/v3 结尾",
         "note": "套餐 Key 与按量不通用"},
    ),
    "hunyuan": (
        {"id": "api", "label": "按量", "provider": "hunyuan",
         "base_url": "https://api.hunyuan.cloud.tencent.com/v1", "model": "hunyuan-pro",
         "hint": "OpenAI 兼容，以 /v1 结尾", "note": ""},
        {"id": "plan", "label": "套餐", "provider": "hunyuan",
         "base_url": "https://api.lkeap.cloud.tencent.com/coding/v3",
         "model": "tc-code-latest",
         "hint": "OpenAI 兼容，以 /coding/v3 结尾",
         "note": "套餐仅限在编程工具内交互使用"},
    ),
    "mimo": (
        {"id": "api", "label": "按量", "provider": "mimo",
         "base_url": "https://api.xiaomimimo.com/v1", "model": "mimo-v2.6-pro",
         "hint": "OpenAI 兼容，以 /v1 结尾", "note": ""},
        {"id": "plan", "label": "套餐", "provider": "mimo",
         "base_url": "https://token-plan-cn.xiaomimimo.com/v1",
         "model": "mimo-v2.6-pro",
         "hint": "OpenAI 兼容，以 /v1 结尾",
         "note": "套餐 Key 以 tp- 或 ttp- 开头"},
    ),
}

#: 可以不带 key 的卡。
#:
#: `ollama` / `lmstudio` 是本地端点，`other` 指向用户自建/中转的服务，
#: 可能压根不验 key。其余都要 key。
#:
#: 这个集合只回答"建的时候允不允许空着"，不改变建的动作 ——
#: `api` 留空依然是合法的（见 `_api_of`）。它挡的是拿空 key 去联网：
#: 那一次请求会带着 `not-needed` 占位串出门（`providers/openai_compat.py`），
#: 上游回一句"你的 key 末四位 eded 无效"，而用户手里那把 key 一个字符都没存进去。
KEYLESS_CARDS: frozenset[str] = frozenset({"ollama", "lmstudio", "other"})

#: 判据 1。每张卡各自一条上限（不是全局）。
MAX_PER_CARD = 10

#: 判据 5：超限拒，不截断。四个字段各一条上限。
MAX_NAME, MAX_MODEL, MAX_URL, MAX_API = 40, 120, 300, 400

#: 判据 2 的窗口那一格（「高级选项」）。填了就按它来。
#: 上下界只防手滑（`0` / `1e9`），不是产品判断。
WINDOW_MIN, WINDOW_MAX = 1_024, 10_000_000

#: 自定义请求头（「高级选项」）。中转站/自建端点常要求额外的一两个头。
#:
#: 只收数据，不收表达式；名字按 HTTP 的 token 语法，值里不许出现换行 ——
#:   换行能把一条头拆成两条，那是请求走私的形状，不是"用户填错"。
#: 这几条由 HTTP 栈自己写，用户设了只会把请求弄坏：
_HEADER_FORBIDDEN: frozenset[str] = frozenset({
    "host", "content-length", "transfer-encoding", "connection",
    "upgrade", "expect", "te", "trailer",
    # 鉴权头由 `api` 那一格生成（Bearer）。两处同时写，"哪一条生效"取决于
    #   SDK 合并顺序；让用户改 `api` 才是单一入口。
    "authorization", "proxy-authorization", "proxy-authenticate",
})
MAX_HEADERS = 20
MAX_HEADER_NAME, MAX_HEADER_VALUE = 64, 2_048
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_HEADER_VALUE_BAD_RE = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")

#: 能力覆盖开关 —— 条目自己的三态。
#:
#: 由来：能力按 `(provider, model)` 查表，而表是外部维护、会错的
#: （表可能把实际能读图的模型记成 `input: ["text"]`）。用户在端配置页
#: 建的条目（中转站 / 自建模型）常常查不到，而唯一的覆盖口是改
#: `config.yaml`，它只对 `config.yaml` 里那个模型生效，条目没有自己的口。
#:
#:   auto = 不表态（查表 > 默认；与 `config.yaml` 没写这一格逐字同义）
#:   on   = 强制能（映射成 `supports_vision: True`，比表高）
#:   off  = 强制不能（映射成 `supports_vision: False`，比表高）
#:
#: `off` 是"用户自己关" —— 与 `_capability` 那条「表可以开、不可以关」
#:   不冲突：那条说的是表的否定不承重，用户自己关是另一回事。
CAP_KEYS: tuple[str, ...] = ("vision", "audio")
CAP_MODES: tuple[str, ...] = ("auto", "on", "off")
DEFAULT_CAPABILITIES: dict[str, str] = {k: "auto" for k in CAP_KEYS}
_CAP_MODEL_KEY: dict[str, str] = {"vision": "supports_vision",
                                  "audio": "supports_audio"}
_CAP_LABEL: dict[str, str] = {"vision": "图片", "audio": "音频"}

#: `providers/` 的根 —— 按模块位置算，不按 cwd 算。
#:
#: 不能用相对路径 `Path("providers")`（与 `bus/core.py` 同一个口径，
#:   生产里 cwd 就是仓根）：测试跑在沙箱里（cwd 是个临时目录），那里
#:   根本没有 `providers/`，`preflight` 恒回"装不上"，**「设为默认」
#:   在那条 HTTP 测试里恒失败**，而症状看起来像"这条配置本身有问题"。
#: 判据是两样东西的性质不一样：
#:   · `providers/` 是代码，它跟着模块走（打包后在 `resources/app/providers`，也在那儿）；
#:   · 账本（`data/runtime/…`）是用户数据，它跟着 cwd 走（沙箱要靠它隔离）。
#: 这里永远走模块位置（开发树也如此），与 `bus/core.py` 那条
#:   `_paths.asset_dir("providers")` 只在"cwd ≠ 仓根"时分叉，而两边都指向
#:   同一棵代码树：`asset_dir` 在开发树返回相对路径（测试夹具靠 chdir 隔离），
#:   这一处不能那样 —— 沙箱里 cwd 是临时目录，相对路径会让 `preflight` 恒回"装不上"。
PROVIDERS_DIR = Path(__file__).resolve().parent.parent / "providers"

#: 老配置里 `provider:` 那个字段 → 新卡片的对应表。
#:
#: 它和 `CARD_PROVIDER` 不是同一张表的反向 —— 老 `config.yaml` 里
#: `glm` / `kimi` 写的是厂商名，而 `providers/` 下的目录叫 `zhipu` / `moonshot`。
#: 两张表各有各的用途（这张只管一次性播种），所以不强行合并。
_LEGACY_PROVIDER_CARD: dict[str, str] = {
    "anthropic": "claude",
    "openai": "gpt",
    "deepseek": "deepseek",
    "qwen": "qwen",
    "glm": "glm",
    "kimi": "kimi",
    "gemini": "gemini",
    "grok": "grok",
    "minimax": "minimax",
    "volcengine": "volcengine",
    "hunyuan": "hunyuan",
    "mimo": "mimo",
}

_LOCK = threading.Lock()

#: 账本的内存镜像。不是真相源 —— 真相是那两个文件（同 `groups._cache`）。
#: `None` = 还没装载过（与"装载了但是空的"是两件事）。
_cache: dict | None = None
_creds: dict | None = None

#: 建好的 provider 实例：`{cid: (updated_at, 实例)}`。
#:
#: 它与上面两格不是一类东西：那两格是账本的内存镜像，这一格是
#: 派生出来的机器（里面有 httpx 客户端、连接池）。缓存它的理由是**轮首每轮
#: 都问**——不缓存就是每轮一次 `import` + 构造。
#:
#: 失效判据挂在 `updated_at` 上（不是"记得清"）：用户改了那条配置
#:   （换模型 / 换地址 / 换 key），`update()` 会刷新 `updated_at`，指纹失配
#:下一轮重建。这正是「改会话模型 = 一次冷启动 + 出声」的落地 ——
#:   改完当场就该是新的那个，而不是等重启。
#: 不用 `_cache` 那条"重新装载整个文件"的路：那会让别的会话的实例
#:   一起被丢掉（一百多个会话各重建一次 = 一轮里几十次 import）。
_INSTANCES: dict[str, tuple[float, object]] = {}


# ----------------------------------------------------------------------
# 读 / 写（形状照 `core/groups.py` —— 同一族的账本，不另造一套）
# ----------------------------------------------------------------------

def _read(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception as exc:                                    # noqa: BLE001
        # 读不动，当空。判据同 `groups._read`：宁可让用户重配一次，
        #   不可凭一个读不动的文件把界面上那几张卡渲染成半截。
        #   但不重播种 —— 重播会把用户删掉的条目复活（见 `load()`）。
        print(f"[model_configs] ledger unreadable ({type(exc).__name__}: {exc}) - treating as empty")
        return {}
    return raw if isinstance(raw, dict) else {}


def _write(path: Path, data: dict) -> None:
    """原子写：临时文件 + `os.replace`（同 `groups._write`）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _empty() -> dict:
    """空账本的形状。 `default` 与 `configs` 同一个文件 ——
    一个写者、一把锁、一次原子写（分成两个文件就要回答"写了一半怎么办"）。"""
    return {"configs": {}, "default": "", "seeded_at": 0.0}


def _split_api(configs: dict) -> tuple[dict, dict]:
    """把 `api` 从条目里剥出来（`configs 不含 api`, `creds = {id: api}`）。

    内存层仍分离（判据 4 的后半条没有放宽）：`all_entries()` /
    `_snapshot()` 交出去的条目一个都不带 `api`，所以导出包与界面
    在结构上拿不到明文，不必靠"记得剔"。
    """
    clean: dict = {}
    apis: dict = {}
    for cid, entry in (configs or {}).items():
        if not isinstance(entry, dict):
            continue
        one = dict(entry)
        api = str(one.pop("api", "") or "")
        if api:
            apis[str(cid)] = api
        clean[cid] = one
    return clean, apis


def _write_store(ledger: dict, creds: dict) -> None:
    """单文件落盘：账本 + 每条的 `api`。

    条目里已有的 `api` 先剥掉再按 `creds` 补 —— 两处写同一个键
    会让"改了 api 却没落盘"看起来成功。
    """
    doc = {"configs": {}, "default": ledger.get("default", ""),
           "seeded_at": ledger.get("seeded_at", 0.0)}
    for cid, entry in (ledger.get("configs") or {}).items():
        one = dict(entry)
        one.pop("api", None)
        api = str((creds or {}).get(cid) or "")
        if api:
            one["api"] = api
        doc["configs"][cid] = one
    _write(LEDGER_PATH, doc)


def _normalise(raw: dict) -> dict:
    """把读回来的东西收成账本该有的形状（坏一格不许放倒整本）。

    只丢"当不成一行"的东西（不是字典 / 没有 `card` 这一格）——
      不认识的卡片 id 一律原样保留。判据是"不许静默销毁用户手写的行"：
      将来卡片表若改名（或某张卡暂时摘掉），丢掉 = 用户配的东西无声消失；
      留着，那张卡回来时它自己就回来了。
代价是账本里可能有"渲染不出来"的行，所以 `cards_payload()` 会数出来
      （`orphan_count`）而不是装作没有 —— 这就是本仓库那条「不许静默」。
    """
    out = _empty()
    configs = raw.get("configs")
    if isinstance(configs, dict):
        for cid, entry in configs.items():
            if isinstance(entry, dict) and isinstance(entry.get("card"), str):
                one = dict(entry)
                one["id"] = str(cid)
                out["configs"][str(cid)] = one
    default = raw.get("default")
    out["default"] = str(default) if isinstance(default, str) else ""
    if out["default"] not in out["configs"]:
        # 默认那条没了（被手删/文件改坏），清掉指针，而不是留一个悬空 id。
        #   下游据此走"退回 config.yaml"那条路（fail-open，老行为不变）。
        out["default"] = ""
    try:
        out["seeded_at"] = float(raw.get("seeded_at") or 0.0)
    except (TypeError, ValueError):
        out["seeded_at"] = 0.0
    return out


def _ledger_now() -> dict:
    """当前账本的一份可改副本（调用方在锁里改它）。

    `_cache is None`（没 `load()` 过）时顺手把 `_creds` 也读出来 ——
    否则写入路径会拿一本"有 api 的账本 + 空的 `_creds`"去落盘，
    把别的条目的密钥一起冲掉（单文件之前那条路靠两份文件天然分开）。
    """
    global _creds
    if _cache is None:
        led = _normalise(_read(LEDGER_PATH))
        led["configs"], creds = _split_api(led["configs"])
        if _creds is None:
            _creds = _migrate_legacy_creds(creds, led["configs"])
        return led
    return {"configs": dict(_cache["configs"]), "default": _cache["default"],
            "seeded_at": _cache["seeded_at"]}


def load(*, seed: bool = False) -> dict:
    """装载账本（启动时调一次）。返回副本。

    播种只在 `seed=True` 那次跑（`bus/core.py::init_bus` 调）。

    为什么不把播种挂在"文件不存在"上：
      · 动作顺序依赖 —— 先点「新建」的进程会带着"只有那一条"落盘，文件从此
        存在，老配置永不出现；先 GET 一下才有。那是顺序依赖，不是不变量。
      · `config.yaml` 一时读不动（YAML 坏了 / 被挪走），会写下一本
        空账，迁移永久失效，而界面上是"12 张空卡"，看不出发生过什么。
      · `${VAR}` 的解不开（没跑 `load_dotenv` 的调用者），会把
        9 条配置连空凭据一起落盘，也同样永不重来。
判据换成两个：`seeded_at == 0`（"从没播过"是一条记下来的事实，
      不是从"文件在不在"往回推 —— 来源必须跟着值走）
      且 `_seed_from_config()` 这次真认出了东西（`None` = 没认出，不写不标）。
    """
    global _cache, _creds
    with _LOCK:
        exists = LEDGER_PATH.exists()
        raw = _read(LEDGER_PATH)
        #: 文件在、却读不出账本的形状（坏了 / 被别的东西占了），不播种。
        #:   否则"读坏了"会被当成"从没播过"，把用户删掉的条目全复活。
        #:   `_read` 对"不存在"与"读不动"都回 `{}`（它俩在它那层长得一样），
        #:   所以这里必须另外用 `exists` 把两者分开。
        readable = (not exists) or isinstance(raw.get("configs"), dict)
        cache = _normalise(raw)
        #: 单文件里的 `api` 剥进 `_creds` —— 内存层仍分离（见 `_split_api`）。
        cache["configs"], creds = _split_api(cache["configs"])
        creds = _migrate_legacy_creds(creds, cache["configs"])
        if seed and readable and not cache["seeded_at"]:
            seeded = _seed_from_config()
            if seeded is not None:
                # 并进已有条目（用户可能已经先建过几条）—— 不是覆盖。
                cache["configs"].update(seeded["configs"])
                if not cache["default"]:
                    cache["default"] = seeded["default"]
                cache["seeded_at"] = seeded["seeded_at"]
                for cid, api in (seeded.get("_creds") or {}).items():
                    creds.setdefault(cid, api)
                try:
                    _write_store(cache, creds)
                except Exception as exc:                        # noqa: BLE001
                    print(f"[model_configs] seeding write failed ({type(exc).__name__}: {exc}) - configs still active for this run")
        _cache, _creds = cache, creds
        #: 迁移只在"老凭据文件还在"时写盘一次；写成功才删（见函数 docstring）。
        _retire_legacy_creds()
    return {"configs": dict(_cache["configs"]), "default": _cache["default"],
            "seeded_at": _cache["seeded_at"]}


def _migrate_legacy_creds(creds: dict, known: dict) -> dict:
    """把老凭据文件并进 `creds`（单文件里已有的优先）。

    老文件是单文件存储之前那份 `provider_credentials.json`。
    合并方向：先铺老的，再盖新的 —— 否则"用户在单文件里改过 key"会被旧文件复活。
    只收账本里还有条目的 id：孤儿 key 既不写盘也会在下次装载时消失，
    留着它只会让这一轮 `api_for` 回一个"落不了盘的答案"。
    """
    try:
        if not CREDS_PATH.exists():
            return creds
        legacy = _read(CREDS_PATH)
    except Exception as exc:                                    # noqa: BLE001
        print(f"[model_configs] old credential file unreadable ({type(exc).__name__}: {exc}) - skipping migration")
        return creds
    if not isinstance(legacy, dict) or not legacy:
        return creds
    merged = {str(k): str(v) for k, v in legacy.items()
              if isinstance(v, str) and v and str(k) in (known or {})}
    merged.update({k: v for k, v in (creds or {}).items() if v})
    return merged


def _retire_legacy_creds() -> None:
    """老凭据文件已并入单文件，写一次盘、删掉它（第二处明文不许留）。

    只在"新凭据真的落到了单文件里"之后才删：删掉一份没备份的明文
    是不可逆的，而"下次启动再试"是免费的。
    """
    if not CREDS_PATH.exists():
        return
    try:
        _write_store(_cache or _empty(), _creds or {})
        CREDS_PATH.unlink()
        print("[model_configs] old credential file merged into model_configs.json, original removed")
    except Exception as exc:                                    # noqa: BLE001
        print(f"[model_configs] old credential migration incomplete ({type(exc).__name__}: {exc}) - will retry on next load")


def all_entries() -> dict:
    """当前全部配置条目（懒加载）。返回副本。"""
    led = _snapshot()
    return {"configs": dict(led["configs"]), "default": led["default"],
            "seeded_at": led["seeded_at"]}


def merge_ledger(entries: dict, default: str = "") -> dict:
    """把另一个账本的条目并进来（「导入设置包」用）。返回计数。

    判据：按 id 并、不删任何本地条目（导入是"加上"，不是"替换"）——
      与 `NEVER_RESTORE` 同一条：别人的包不许把你本机的东西抹掉。
    每条都过 `create` 那套校验（card / name / model / base_url / window /
      capabilities）—— 包是外来的数据，不做形状校验就等于让它往账本里写任意字段。
    每卡上限（`MAX_PER_CARD`）照旧；超了跳过并报数，不静默。
    id 只收形状安全的（`[A-Za-z][A-Za-z0-9_-]{0,63}`），否则另铸一个 ——
      它是字典键，会被拼进 `data/providers/<dir>` 那类路径。

    返回 `{added, updated, skipped, bad, default}`；`bad` 是没通过校验的那几条
    （带一句为什么），调用方要把它们说给用户听。
    """
    global _cache
    added = updated = skipped = 0
    bad: list = []
    changed = False
    import re as _re
    _id_re = _re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
    with _LOCK:
        ledger = _ledger_now()
        for cid, raw in (entries or {}).items():
            if not isinstance(raw, dict):
                bad.append("%s（不是对象）" % (cid,))
                continue
            try:
                card = card_of(raw.get("card"))
                clean = {
                    "card": card,
                    "name": _text(raw.get("name"), MAX_NAME, "配置名称")
                            or CARD_LABEL[card],
                    "model": _text(raw.get("model"), MAX_MODEL, "模型名"),
                    "base_url": base_url_of(raw.get("base_url", "")),
                    "window": window_of(raw.get("window")),
                    "capabilities": capabilities_of(raw.get("capabilities")),
                }
                if not clean["model"]:
                    raise ModelConfigError("模型名是空的")
            except (ModelConfigError, KeyError, TypeError, ValueError) as exc:
                bad.append("%s（%s）" % (cid, exc))
                continue
            key = cid if isinstance(cid, str) and _id_re.match(cid) else new_id()
            cur = ledger["configs"].get(key)
            if cur is not None:
                entry = dict(cur)
                entry.update(clean)
                entry["updated_at"] = time.time()
                ledger["configs"][key] = entry
                updated += 1
                changed = True
                continue
            same = sum(1 for e in ledger["configs"].values()
                       if e.get("card") == card)
            if same >= MAX_PER_CARD:
                skipped += 1
                continue
            ledger["configs"][key] = {"id": key, **clean,
                                      "created_at": time.time(),
                                      "updated_at": time.time()}
            added += 1
            changed = True
        if not ledger["default"] and default and default in ledger["configs"]:
            ledger["default"] = default
            changed = True
        if changed:
            _cache = ledger
            _persist(ledger, _creds or {})
        out_default = ledger["default"]
    return {"added": added, "updated": updated, "skipped": skipped,
            "bad": bad, "default": out_default}


def import_apis(mapping: dict) -> int:
    """把设置包加密段里的密钥写回账本（`settings_transfer` 专用）。

    只认账本里已有的 id —— 不认识的丢掉：导入的 `model_configs` 段
    结构上不含 api（见 `_split_api`），所以密钥必须靠这段单独搬；
    但一个外来包不许往账本里加行。
    """
    global _creds
    if not isinstance(mapping, dict):
        return 0
    n = 0
    with _LOCK:
        ledger = _ledger_now()
        known = ledger["configs"]
        creds = dict(_creds or {})
        for cid, api in mapping.items():
            cid = str(cid or "").strip()
            api = str(api or "").strip()
            if cid in known and api:
                creds[cid] = api
                n += 1
        if n:
            _creds = creds
            _persist(ledger, creds)
    return n


def _snapshot() -> dict:
    if _cache is None:
        return load()
    return _cache


def get(cid: str) -> dict | None:
    """取一条。不存在回 `None`（不是空字典 —— 两者在调用方长得一样，
    而"没有这条"与"这条是空的"是两件事）。

    副本要够深：`capabilities` 是嵌套字典，`dict(entry)` 只拷一层
调用方一句 `entry["capabilities"]["vision"] = ...` 会把内存里的真账本
      改掉，而且没有任何东西会红（只改了一个本地副本，下一次 `cards_payload()`
      却看到了那个值）。
      判据：回给调用方的副本，改了不许影响真账本。
    """
    entry = _snapshot()["configs"].get(str(cid or "").strip())
    return _copy_entry(entry) if entry else None


def _copy_entry(entry: dict) -> dict:
    """一行的够深副本（`capabilities` / `headers` 是嵌套字典 —— 见 `get`）。"""
    out = dict(entry)
    if isinstance(out.get("capabilities"), dict):
        out["capabilities"] = dict(out["capabilities"])
    if isinstance(out.get("headers"), dict):
        out["headers"] = dict(out["headers"])
    return out


def default_id() -> str:
    """「默认启用」的那条 id。没有默认回 `""` —— 那是合法状态
    （此时下游退回 `config.yaml` 的 `model:`，老行为不变）。"""
    return str(_snapshot().get("default") or "")


def _env_name_of(cid: str) -> str:
    """配置名 → 环境变量后缀（大写，非字母数字变 `_`）。认不出回空串。"""
    entry = (_snapshot().get("configs") or {}).get(str(cid or "")) or {}
    return re.sub(r"[^A-Za-z0-9]+", "_", str(entry.get("name") or "")).strip("_").upper()


def _env_override(cid: str, base: str) -> str:
    """环境变量覆盖：`<BASE>_<配置名>` 优先，裸 `<BASE>` 兜底。

    "一族"= api / 地址 / 模型名三格各一根；脚本与 CI 用。
    带名字的更具体，必须先查 —— 否则默认档的裸名会盖掉具体档。
    """
    names = []
    nm = _env_name_of(cid)
    if nm:
        names.append("%s_%s" % (base, nm))
    names.append(base)
    for n in names:
        v = os.environ.get(n)
        if v and v.strip():
            return v.strip()
    return ""


def api_for(cid: str) -> str:
    """取一条的 api 明文。这是全模块唯一一个明文出口（判据 4）。

    谁能调它：建 provider 实例那条路（`provider_for`）。端点与界面一律不许——
      它们走 :func:`masked`。
    环境变量优先 —— 覆盖的是"这一次跑用哪把钥匙"，不落盘。
    """
    env = _env_override(cid, "CRANNIA_API_KEY")
    if env:
        return env
    if _creds is None:
        load()
    return str((_creds or {}).get(str(cid or "").strip()) or "")


def masked(cid: str) -> dict:
    """打码过的凭据摘要 —— 端点与界面只许拿这一份。

    回 `{"has_api": bool, "api_tail": "abcd"}`。尾 4 位是为了让用户能认出
    自己填的是哪一把（多把 key 时这是唯一的区分手段），而不是为了泄密。
    """
    api = api_for(cid)
    return {"has_api": bool(api), "api_tail": api[-4:] if len(api) >= 4 else ""}


# ----------------------------------------------------------------------
# 判据（纯函数 —— 建/改两条路共用同一套，判据 7）
# ----------------------------------------------------------------------

class ModelConfigError(ValueError):
    """入参不合法。消息说得出是哪一条判据（够用户改）。

    继承 `ValueError`：端点那边 `except ValueError` 就能回 400，
    不必再 import 这个类（少一处耦合，同 `groups.GroupError`）。
    """


def _text(raw, limit: int, what: str) -> str:
    """取一段文本。超限拒，不截断（判据 5）。"""
    s = str(raw if raw is not None else "").strip()
    if len(s) > limit:
        raise ModelConfigError("%s太长（%d 字 > 上限 %d 字）" % (what, len(s), limit))
    return s


def card_of(raw) -> str:
    """卡片 id。不在卡片表里，拒（带路线：把合法的列出来）。"""
    cid = str(raw or "").strip()
    if cid not in CARD_PROVIDER:
        raise ModelConfigError("没有这张卡片：%r（合法的有：%s）"
                               % (raw, "、".join(CARD_IDS)))
    return cid


def provider_dir_of(card: str) -> str:
    """卡片 → `providers/` 下的目录名（判据 3：大类隐含协议）。"""
    return CARD_PROVIDER[card_of(card)]


def modes_of(card: str) -> tuple[dict, ...]:
    """一张卡的全部计费方式。没列出的卡有一条隐式默认通道。

    隐式那条的 `provider` 就是卡片自己的目录、地址留空（= 用 manifest
    默认值）—— 与这张表不存在时的行为逐字相同。
    """
    known = CARD_MODES.get(str(card or ""))
    if known:
        return known
    dirname = CARD_PROVIDER.get(str(card or ""), "")
    return ({"id": "", "label": "", "provider": dirname,
             "base_url": "", "model": "", "hint": "", "note": ""},)


def default_mode_id(card: str) -> str:
    """默认通道的 id —— 条目上存空串时就是它。"""
    modes = modes_of(card)
    return str(modes[0].get("id") or "")


def mode_of(entry) -> dict:
    """条目实际走的通道。

    存的 id 认不出来（卡片改过表、账本被手改）时落回默认通道，
      而不是让整条配置变成"装不上" —— 与 `capability_modes` 同一条方向。
    """
    e = entry or {}
    card = str(e.get("card") or "")
    modes = modes_of(card)
    want = str(e.get("mode") or "")
    for m in modes:
        if str(m.get("id") or "") == want:
            return m
    return modes[0]


def mode_id_for(card: str, raw) -> str:
    """校验并规范化用户交上来的 mode。空串 = 默认通道。"""
    card = card_of(card)
    mid = str(raw or "").strip()
    modes = modes_of(card)
    ids = [str(m.get("id") or "") for m in modes]
    if not mid:
        return ""
    if mid not in ids:
        raise ModelConfigError(
            "「%s」没有这种计费方式：%r（可选：%s）"
            % (CARD_LABEL[card], raw,
               "、".join("%s(%s)" % (m.get("label") or "默认", m.get("id") or "默认")
                        for m in modes)))
    return mid


def provider_dir_for(entry) -> str:
    """条目 → `providers/` 目录（默认通道 = 卡片自己的目录）。"""
    return str(mode_of(entry).get("provider") or CARD_PROVIDER.get(
        str((entry or {}).get("card") or ""), ""))


def base_url_of(raw) -> str:
    """请求地址。允许留空 —— 留空 = 用那家 provider 自带的地址
    （老 `config.yaml` 里 anthropic 那条就没有 `base_url`）。
    填了就必须是 http(s)。"""
    s = _text(raw, MAX_URL, "请求地址")
    if s and not (s.startswith("http://") or s.startswith("https://")):
        raise ModelConfigError("请求地址要以 http:// 或 https:// 开头（收到 %r）" % s)
    return s


def _header_pairs(raw) -> list[tuple[str, str]]:
    """自定义请求头入参 → `[(name, value)]`。建与改用同一套判据。

    收两种形状：`{名字: 值}` 与 `[{"name": ..., "value": ...}]`（界面发后者）。
    名字重复（忽略大小写）拒 —— "两条同名头谁生效"没有正确答案。
    """
    if raw is None or raw == "":
        return []
    pairs: list[tuple[str, str]] = []
    if isinstance(raw, dict):
        items = list(raw.items())
    elif isinstance(raw, (list, tuple)):
        items = []
        for it in raw:
            if isinstance(it, dict):
                items.append((it.get("name"), it.get("value")))
            elif isinstance(it, (list, tuple)) and len(it) == 2:
                items.append((it[0], it[1]))
            else:
                raise ModelConfigError("请求头要写成 {名字: 值} 或 [{name, value}]")
    else:
        raise ModelConfigError("请求头要写成 {名字: 值} 或 [{name, value}]")
    if len(items) > MAX_HEADERS:
        raise ModelConfigError("请求头最多 %d 条（收到 %d 条）" % (MAX_HEADERS, len(items)))
    seen: set[str] = set()
    for name, value in items:
        n = str(name if name is not None else "").strip()
        v = str(value if value is not None else "").strip()
        if not n:
            raise ModelConfigError("请求头名字不能空")
        if len(n) > MAX_HEADER_NAME:
            raise ModelConfigError("请求头名字太长：%s（上限 %d 字）" % (n, MAX_HEADER_NAME))
        if not _HEADER_NAME_RE.match(n):
            raise ModelConfigError("请求头名字里有不允许的字符：%r" % n)
        low = n.lower()
        if low in _HEADER_FORBIDDEN:
            raise ModelConfigError("「%s」这一条由客户端自己写，不能自定义" % n)
        if len(v) > MAX_HEADER_VALUE:
            raise ModelConfigError("请求头「%s」的值太长（上限 %d 字）" % (n, MAX_HEADER_VALUE))
        if _HEADER_VALUE_BAD_RE.search(v):
            raise ModelConfigError("请求头「%s」的值里不许有换行或控制字符" % n)
        if low in seen:
            raise ModelConfigError("请求头「%s」写了两次" % n)
        seen.add(low)
        pairs.append((n, v))
    return pairs


def headers_of(raw) -> dict[str, str]:
    """新建一条时收请求头：空值的条目丢掉（没有值的头没有意义）。"""
    return {n: v for n, v in _header_pairs(raw) if v}


def merge_headers(old, raw) -> dict[str, str]:
    """改一条时合并请求头。

    - 传上来的名字：值非空 = 覆盖；值为空 = 保留旧值（界面拿不到明文，
      空值就是"这一条没改"）；
    - 没提到的名字 = 删掉（界面删掉一行就是删掉一条）；
    - 空字典 = 全部清空。
    """
    prev = dict(old) if isinstance(old, dict) else {}
    out: dict[str, str] = {}
    by_low = {str(k).lower(): (str(k), str(v)) for k, v in prev.items()}
    for name, value in _header_pairs(raw):
        if value:
            out[name] = value
        elif name.lower() in by_low:
            k, v = by_low[name.lower()]
            out[k] = v
    return out


def headers_masked(entry) -> list[dict]:
    """请求头的显示形态：名字 + 值尾 4 位（与 `masked` 同一条判据）。"""
    raw = (entry or {}).get("headers")
    if not isinstance(raw, dict):
        return []
    out = []
    for name, value in raw.items():
        v = str(value or "")
        out.append({"name": str(name), "value_tail": v[-4:] if len(v) >= 4 else ""})
    return out


def window_of(raw) -> int | None:
    """上下文容量（「高级选项」）。留空 = `None` = 交给"查表/实际"那几层去定。

    `bool` 不算整数（`isinstance(True, int)` 是 `True` ——
    「`effort_level: true` 会被当成档 1」是同一个坑）。
    """
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool) or not isinstance(raw, int):
        try:
            raw = int(str(raw).strip())
        except (TypeError, ValueError):
            raise ModelConfigError("上下文容量要填整数（收到 %r）" % (raw,))
    if not WINDOW_MIN <= raw <= WINDOW_MAX:
        raise ModelConfigError("上下文容量超出合理范围：%d（只许 %d ~ %d）"
                               % (raw, WINDOW_MIN, WINDOW_MAX))
    return raw


def _api_of(raw) -> str:
    """api。允许留空（本地 provider 有的不要 key）。"""
    return _text(raw, MAX_API, "api")


def capability_modes(entry) -> dict:
    """读那一侧：条目里的三态能力覆盖 → 规范化字典。

    坏值不抛 —— 账本可以被手改、也可能被老版本写过。一条坏值不许把
      整条配置变成"装不上"（那会让用户连改都改不了）。
不认识的值落回 `auto`，并出声（不静默）。
    """
    raw = (entry or {}).get("capabilities")
    out = dict(DEFAULT_CAPABILITIES)
    if not isinstance(raw, dict):
        return out
    for key in CAP_KEYS:
        value = raw.get(key)
        if value is None:
            continue
        mode = str(value).strip().lower()
        if mode in CAP_MODES:
            out[key] = mode
        else:
            print(f"[model_configs] capabilities.{key}={value!r} not recognized - treating as auto (only auto / on / off accepted)")
    return out


def capabilities_of(raw, *, base=None) -> dict:
    """写那一侧：三态覆盖 → 规范化字典。不合规，`ModelConfigError`。

    `raw is None` = 这一格什么都没说，原样返回 `base`（更新时"不动"）。
      `create` 那边传 `None` 得到的就是全 `auto`。
    只认那三个字符串 —— 坏值拒，不静默夹取。
       `True` / `1` 也拒：`str(True).lower()` 是 `"true"`，不在那三个里。
    """
    out = capability_modes({"capabilities": base}) if base is not None \
        else dict(DEFAULT_CAPABILITIES)
    if raw is None:
        return out
    if not isinstance(raw, dict):
        raise ModelConfigError("capabilities 要是对象（收到 %s）"
                               % type(raw).__name__)
    unknown = [str(k) for k in raw if k not in CAP_KEYS]
    if unknown:
        raise ModelConfigError("capabilities 没有这几格：%s（只有 %s）"
                               % ("、".join(unknown), " / ".join(CAP_KEYS)))
    for key in CAP_KEYS:
        if key not in raw:
            continue
        value = raw[key]
        if value is None:                       # 显式 null = 清回 auto
            out[key] = "auto"
            continue
        mode = str(value).strip().lower()
        if mode not in CAP_MODES:
            raise ModelConfigError("「%s」能力只能是 %s（收到 %r）"
                                   % (_CAP_LABEL[key], " / ".join(CAP_MODES), value))
        out[key] = mode
    return out


# ----------------------------------------------------------------------
# 写
# ----------------------------------------------------------------------

def _persist(ledger: dict, creds: dict) -> None:
    """单文件写一次。写不进去照样算成功（本次运行内是真的）——
    同 `groups.create` 那条；但要说出来。"""
    try:
        _write_store(ledger, creds)
    except Exception as exc:                                    # noqa: BLE001
        print(f"[model_configs] storage write failed ({type(exc).__name__}: {exc}) - changes remain active for this run")


def create(*, card, name, model, base_url="", api="", window=None,
           capabilities=None, mode="", headers=None) -> dict:
    """建一条配置。不合规，`ModelConfigError`（一个字节都不落盘 ——
    同 `skill_factory` 那条"先体检、后落盘"）。"""
    card = card_of(card)
    clean = {
        "card": card,
        #: 同一张卡的不同计费方式（空串 = 这张卡的默认通道）。
        "mode": mode_id_for(card, mode),
        "name": _text(name, MAX_NAME, "配置名称") or CARD_LABEL[card],
        "model": _text(model, MAX_MODEL, "模型名"),
        "base_url": base_url_of(base_url),
        "window": window_of(window),
        #: 缺省 = 两格都 `auto`（= 老条目/老调用方的行为，一个字节不变）。
        "capabilities": capabilities_of(capabilities),
        #: 自定义请求头（中转站的额外头）。空 = 不额外带任何头。
        "headers": headers_of(headers),
    }
    if not clean["model"]:
        raise ModelConfigError("模型名不能空（它就是发到上游的那个串）")
    api = _api_of(api)

    global _cache, _creds
    cid = new_id()
    now = time.time()
    entry = {"id": cid, **clean, "created_at": now, "updated_at": now}
    with _LOCK:
        ledger = _ledger_now()
        #: 判据 1 的上限在锁里判。数在锁外面的话，两次并发的新建会各自
        #:   看到 9 条、各自通过 —— 而这里确实是并发的（WebUI 是 `waitress
        #:   threads=12`）。这是本模块唯一一处必须在临界区里判的判据
        #:   （别的都只看入参，与并发无关）。同 `groups.create` 那条。
        same = sum(1 for e in ledger["configs"].values() if e.get("card") == card)
        if same >= MAX_PER_CARD:
            raise ModelConfigError("「%s」这张卡最多 %d 条配置（已经有 %d 条）—— "
                                   "先删一条，或者改用别的大类。"
                                   % (CARD_LABEL[card], MAX_PER_CARD, same))
        ledger["configs"][cid] = entry
        creds = dict(_creds or {})
        if api:
            creds[cid] = api
        # 第一条配置自动成为默认（判据：没有默认时下游要退回 config.yaml，
        #   而用户刚建的第一条显然就是他想要的）—— 之后改默认只能走 `set_default`。
        if not ledger["default"]:
            ledger["default"] = cid
        _cache, _creds = ledger, creds
        _persist(ledger, creds)
    return _copy_entry(entry)


#: `update` 的"这一格没传"哨兵。与 `None` 必须分开：`window=None` 是
#: 「把容量清空，交给查表」，而"没传"是「别动它」。
_UNSET = object()


def update(cid: str, *, name=_UNSET, model=_UNSET, base_url=_UNSET,
           api=_UNSET, window=_UNSET, capabilities=_UNSET,
           mode=_UNSET, headers=_UNSET) -> dict:
    """改一条。只改传上来的那几格（缺席 = 不动它）。`KeyError` = 没有这条。

    别写成"没传就当空"（那会把配置名清成卡片名，而用户只是改了个地址）。
    `capabilities` 缺席 = 不动；传了就按格合并（只给了 `vision` 时
      `audio` 保持原值 —— 不是把没提的那格重置成 auto）。
    """
    cid = str(cid or "").strip()
    global _cache, _creds
    with _LOCK:
        ledger = _ledger_now()
        if cid not in ledger["configs"]:
            raise KeyError(cid)
        entry = dict(ledger["configs"][cid])
        if mode is not _UNSET:
            entry["mode"] = mode_id_for(str(entry.get("card") or ""), mode)
        if name is not _UNSET:
            entry["name"] = _text(name, MAX_NAME, "配置名称") or CARD_LABEL[entry["card"]]
        if model is not _UNSET:
            m = _text(model, MAX_MODEL, "模型名")
            if not m:
                raise ModelConfigError("模型名不能空")
            entry["model"] = m
        if base_url is not _UNSET:
            entry["base_url"] = base_url_of(base_url)
        if window is not _UNSET:
            entry["window"] = window_of(window)
        if capabilities is not _UNSET:
            # 按格合并（`base` 是现值）—— 只给了 `vision` 时 `audio` 不动。
            entry["capabilities"] = capabilities_of(
                capabilities, base=entry.get("capabilities"))
        if headers is not _UNSET:
            # 按名字合并：空值 = 保留旧值，没提到的名字 = 删掉
            #   （界面拿不到明文，空值就是"这一条没改"）。
            entry["headers"] = merge_headers(entry.get("headers"), headers)
        entry["updated_at"] = time.time()
        ledger["configs"][cid] = entry
        creds = dict(_creds or {})
        if api is not _UNSET:
            a = _api_of(api)
            # 传空串 = 清掉（用户按了"清空"），而不是"不动"。
            #   两种意图靠传不传这一格区分，不靠值。
            if a:
                creds[cid] = a
            else:
                creds.pop(cid, None)
        _cache, _creds = ledger, creds
        _persist(ledger, creds)
    return _copy_entry(entry)


def set_default(cid: str) -> dict:
    """把某一条设为「默认启用」。`KeyError` = 没有这条。"""
    cid = str(cid or "").strip()
    global _cache
    with _LOCK:
        ledger = _ledger_now()
        if cid not in ledger["configs"]:
            raise KeyError(cid)
        ledger["default"] = cid
        _cache = ledger
        _persist(ledger, dict(_creds or {}))
    return _copy_entry(ledger["configs"][cid])


def delete(cid: str) -> bool:
    """删一条。返回是不是真的删掉了一条。

    默认那条不许删 —— 删了之后"用什么模型"会静默退回 `config.yaml`，
      而用户在界面上做的是一个明确的删除动作，不该顺带换掉模型。
拒，且带路线（"先指定另一个默认"）。
    """
    cid = str(cid or "").strip()
    global _cache, _creds
    with _LOCK:
        ledger = _ledger_now()
        if cid not in ledger["configs"]:
            return False
        if ledger["default"] == cid:
            others = [e for e in ledger["configs"].values() if e["id"] != cid]
            route = ("先把另一条设为默认，再删它。" if others else
                     "这是唯一的一条配置，删了就没有模型可用了。")
            raise ModelConfigError("「默认启用」的那条不能删 —— %s" % route)
        ledger["configs"].pop(cid, None)
        creds = dict(_creds or {})
        creds.pop(cid, None)
        _cache, _creds = ledger, creds
        _persist(ledger, creds)
    return True


def new_id() -> str:
    """铸一个配置 id。判据 6：不是会话键、也不是用户的输入。"""
    return "m" + uuid.uuid4().hex[:8]


# ----------------------------------------------------------------------
# 一次性播种：把 `config.yaml` 的 `models:` 段搬进来（用户口径：我搬，不给按钮）
# ----------------------------------------------------------------------

def _raw_legacy_hints() -> tuple[int, int]:
    """从原始 `config.yaml` 文本里数两件事：`${VAR}` 的条数、带多把 key 的条数。

    为什么不复用 `load_config` 的结果：它已经解析过 `${VAR}`（解不开的
      变空串），在那上面判"有没有占位符"恒假。这两件事问的是文件里写了什么，
      不是跑起来是什么，所以必须读原文。
    """
    try:
        import yaml
        raw = yaml.safe_load(Path("config.yaml").read_text(encoding="utf-8"))
    except Exception:                                           # noqa: BLE001
        return 0, 0
    models = raw.get("models") if isinstance(raw, dict) else None
    if not isinstance(models, dict):
        return 0, 0
    placeholders = pools = 0
    for row in models.values():
        if not isinstance(row, dict):
            continue
        if "${" in str(row.get("api_key") or ""):
            placeholders += 1
        pool = row.get("api_keys")
        if isinstance(pool, list) and len(pool) > 1:
            pools += 1
    return placeholders, pools


def _seed_from_config() -> dict | None:
    """把老 `config.yaml` 的 `models:` 段搬成配置条目。

    回 `None` = "这次没搬成，别记账、下次再说" —— 三种情形：
      · `config.yaml` 读不动（YAML 坏了 / 被挪走 / 沙箱里根本没有）；
      · 它没有 `models:` 段（本来就没有可搬的）；
      · `${VAR}` 解不开 —— 这次跑在一个没先 `load_dotenv` 的调用者里，
        `os.environ` 是空的。这一条是最危险的：搬下去就等于把 N 条配置
        连同空凭据一起落盘，而 `seeded_at` 一写就永不重来
用户回来看到的是"N 条都在、每条 `has_api: false`"。

    搬什么、不搬什么：
      · ✅ 老 `models:` 的每一条 —— 名字照抄老键，`api` 用展开后的真值；
      · ❌ 不搬它们的窗口 —— 那几个 65536/131072 是死数
        （整段 `models:` 在运行期零读者）；
      · ✅ 唯一例外：与生效中那条匹配的条目，带上顶层声明的
        `context_window`。理由是「**声明是用户自己写的，最高，不许被悄悄
        改掉**」—— 不带就等于让压缩闸门静默移动。
        搬的是声明值，不是"实际值"（当下两者恰好相等）。
    """
    try:
        from bus.core import load_config
        cfg = load_config("config.yaml")
    except Exception as exc:                                    # noqa: BLE001
        print(f"[model_configs] seeding: config.yaml unreadable ({type(exc).__name__}: {exc}) - skipped, will retry on next load")
        return None

    if not isinstance(cfg, dict):
        return None

    top = cfg.get("model") if isinstance(cfg.get("model"), dict) else {}
    active_provider = str(top.get("provider") or "")
    active_model = str(top.get("model_name") or "")
    top_window = top.get("context_window")

    old = cfg.get("models")
    if not isinstance(old, dict) or not old:
        return None

    led = _empty()
    creds: dict[str, str] = {}
    chosen = ""
    now = time.time()
    #: `${VAR}` 的条数只能从原始文本里数 —— `load_config` 已经把它们
    #:   解析过了（解不开的会变成空串），照解析后的值去数，`"${" in ...` 恒假
    #:那道"环境没就绪就别搬"的闸会恒真地放行（本模块最危险的那条路）。
    placeholders, extra_keys = _raw_legacy_hints()
    cut_names: list[str] = []
    for key, row in old.items():
        if not isinstance(row, dict):
            continue
        card = _LEGACY_PROVIDER_CARD.get(str(row.get("provider") or ""), "other")
        model = str(row.get("model_name") or "")
        if not model:
            continue
        raw_key = str(row.get("api_key") or "")
        cid = new_id()
        clean_name = str(key)
        if len(clean_name) > MAX_NAME:
            cut_names.append(clean_name)
            clean_name = clean_name[:MAX_NAME]
        # 默认那条 = 当前真正在跑的那条（按是事实记，不是拿三项去比出来）。
        is_active = (str(row.get("provider") or "") == active_provider
                     and model == active_model)
        window = None
        if is_active:
            try:
                window = window_of(top_window)
            except ModelConfigError:
                window = None
        led["configs"][cid] = {
            "id": cid, "card": card, "name": clean_name,
            "model": model, "base_url": str(row.get("base_url") or ""),
            "window": window, "created_at": now, "updated_at": now,
        }
        api = raw_key.strip()
        if api and "${" not in api:
            creds[cid] = api
        if is_active and not chosen:
            chosen = cid

    # 一条都没认出来（老配置的形状变了），不记账，让它走 fail-open。
    if not led["configs"]:
        return None

    # 环境没就绪就不搬：老配置里有 `${VAR}`，而一条都没解出来
    #这次跑的进程里 `os.environ` 是空的（没先 `load_dotenv`）。
    if placeholders and not creds:
        print(f"[model_configs] seeding: {placeholders} old configs use `${{VAR}}` and none resolved this time - env vars likely not ready; skipped, will retry on next load")
        return None

    led["default"] = chosen or sorted(led["configs"])[0]
    led["seeded_at"] = now
    # 播种不改 `config.yaml`（它今天仍然是"退回时那条路"的真相源）。
    #: 凭据不在这里写盘 —— 交给 `load()` 一次写单文件（`_write_store`）。
    led["_creds"] = creds
    # 报数要连"其中几条带凭据"一起报 —— `M < N` 正是那条会静默发生的事故
    #   （跑了 / 有变化 / 缺了什么，三件事都要说）。
    print(f"[model_configs] seeded {len(led['configs'])} configs from config.yaml ({len(creds)} with credentials)")
    if extra_keys:
        print(f"[model_configs] seeding: {extra_keys} old configs have multiple keys (rotation pool); only the first was copied")
    if cut_names:
        print(f"[model_configs] seeding: {len(cut_names)} old config names exceeded {MAX_NAME} chars, truncated: {cut_names[:3]}")
    return led


# ----------------------------------------------------------------------
# 给界面/端点的那一份（打码，判据 4）
# ----------------------------------------------------------------------

def card_defaults() -> list[dict]:
    """每张卡的默认值（首次引导 / 命令行用）：id / 名称 / 目录 / 地址 / 默认模型。

    读 provider 的 `manifest.yaml`，不联网。读不到就给空串 ——
    引导那边会退化成"让用户自己填"，而不是拿一张编出来的地址去试。
    """
    import yaml

    out: list[dict] = []
    for cid, label, dirname in CARDS:
        base, model = "", ""
        try:
            p = PROVIDERS_DIR / dirname / "manifest.yaml"
            data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            cfg = data.get("config") or {}
            base = str(cfg.get("base_url") or "")
            model = str(cfg.get("default_model") or "")
        except Exception:                            # noqa: BLE001
            pass
        out.append({"id": cid, "label": label, "provider": dirname,
                    "base_url": base, "default_model": model,
                    #: 这张卡的计费方式（没有切换的卡只有一条默认通道）。
                    "modes": [{"id": str(m.get("id") or ""),
                               "label": str(m.get("label") or ""),
                               "base_url": str(m.get("base_url") or "") or base,
                               "model": str(m.get("model") or "") or model,
                               "hint": str(m.get("hint") or ""),
                               "note": str(m.get("note") or "")}
                              for m in modes_of(cid)],
                    #: 引导那边要据此拦一次"没读到 key 就往下走"。
                    #: 判据留在这里（一处定义），界面不自己抄一张卡名表。
                    "needs_key": cid not in KEYLESS_CARDS})
    return out


def classify_probe_error(err: object) -> str:
    """联通测试失败 -> 该改哪一格的类别。

    认证 / 余额 / 限流 / 地区 / 内容 / 请求 / 上游异常 / 连不上 / 超时
    直接复用 `providers/base.py` 的那两张判据（全仓唯一一份）；
    这里只补它们不管的两类：
      · `model`   —— 模型名不对（报文里带 model 字样的 404）；
      · `address` —— 地址不对（404 但不像模型名）。
    认不出给 `unknown` —— 不装成"网络问题"。
    """
    from providers.base import classify_api_error, classify_transport_error

    kind = classify_transport_error(err)
    if kind:
        return kind
    kind = classify_api_error(err) or ""
    if kind:
        return kind
    text = str(err or "").lower()
    if "model" in text and any(w in text for w in (
            "not found", "not_found", "does not exist", "invalid model",
            "unknown model", "no such model")):
        return "model"
    if "404" in text or "not found" in text:
        return "address"
    return "unknown"


def probe(cid: str) -> tuple[bool, str, str]:
    """拿这条配置真发一次最小请求（首次引导的"联通测试"）。

    与 `preflight` 分工：那条只试装、不联网；这条联网。
    超时由调用方控制（TUI 那边整段子进程有超时，见 `setup.py`）。
    返回 `(通没通, 类别, 一句人话)`；类别是 `classify_probe_error` 的取值，
    通了则为空串。
    """
    why = preflight(cid)
    if why:
        return False, "install", why
    entry = get(cid)
    if not entry:
        return False, "unknown", "没有这条配置"
    #: 要 key 的卡而这条没存 key —— 别出门。
    #:
    #: 出门的话 provider 会带上 `not-needed` 占位串（`openai_compat` 的
    #:   `_KEYLESS_PLACEHOLDER`），上游回一句 "your api key ...eded is
    #:   invalid"（末四位取自那个占位串）—— 用户手里那把 key 却
    #:   一个字符都没进过账本。这句人话比那串谜语省一整轮排查。
    if (str(entry.get("card") or "") not in KEYLESS_CARDS
            and not api_for(cid)):
        return False, "auth", "这条配置没有填 API Key"
    dirname = provider_dir_for(entry)
    if not dirname:
        return False, "install", "这张卡不认识（%r）" % entry.get("card")
    try:
        from bus.loaders.provider_loader import build_provider
        provider, _derived = build_provider(
            PROVIDERS_DIR / dirname, {"model": _model_cfg_of(entry, cid)})
        provider.chat([{"role": "user", "content": "ping"}])
    except Exception as exc:                         # noqa: BLE001
        return (False, classify_probe_error(exc),
                "%s: %s" % (type(exc).__name__, str(exc)[:300]))
    return True, "", ""


def cards_payload() -> dict:
    """`GET /api/model-configs` 的载荷。

    绝不回 api 明文 —— 每条只带 `has_api` + `api_tail`；请求头同理，
      只给名字与值尾。
    卡片表照发全部卡片（空卡也发）—— 界面靠它渲染窗格，
      而"这张卡还没有配置"是要看得见的状态（没读数 ≠ 可以清空）。
    """
    led = _snapshot()
    by_card: dict[str, list] = {c: [] for c in CARD_IDS}
    for entry in led["configs"].values():
        card = entry.get("card")
        if card not in by_card:
            # 卡片表里没有这张卡，渲染不出来，但不能装作没有（`_normalise`
            #   刻意保留了它）。数出来交给界面出声，见下面的 `orphan_count`。
            continue
        mode = mode_of(entry)
        row = {
            "id": entry.get("id"),
            "card": card,
            #: 这一条走的是哪条计费方式。空串 = 隐式默认通道。
            "mode": str(mode.get("id") or ""),
            "mode_label": str(mode.get("label") or ""),
            "name": entry.get("name") or CARD_LABEL.get(card, card),
            "model": entry.get("model") or "",
            "base_url": entry.get("base_url") or "",
            "window": entry.get("window"),
            "is_default": entry.get("id") == led["default"],
            "created_at": entry.get("created_at") or 0,
            "updated_at": entry.get("updated_at") or 0,
            #: 请求头只给名字与值尾 —— 与 api 同一条判据（界面拿不到明文）。
            "headers": headers_masked(entry),
            "header_count": len(entry.get("headers") or {}),
        }
        row.update(masked(entry.get("id")))          # has_api / api_tail
        # 能力跟模型走。端配置页换一条配置时，
        #   用户要看得见"这个模型收不收图 / 收不收音频、这个答案是谁给的"。
        #   这里算的是行为值（与 `build_provider` 同一条 `_capability`），
        #   不是原始表：表可以开、不可以关（见那条的 docstring）。
        try:
            from bus.loaders.provider_loader import _capability
            dirname = provider_dir_for(entry)
            model = str(entry.get("model") or "").strip()
            #: 把用户自己勾的覆盖口喂进同一处判定（别在这里另算一套）。
            modes = capability_modes(entry)
            declared = {_CAP_MODEL_KEY[k]: modes[k] == "on"
                        for k in CAP_KEYS if modes[k] != "auto"}
            if declared:
                declared["capability_source"] = "声明(本配置)"
            vision, vsrc = _capability(declared, "supports_vision", "image", True,
                                       dirname, model)
            audio, asrc = _capability(declared, "supports_audio", "audio", False,
                                      dirname, model)
            row["capabilities"] = {
                "vision": vision, "audio": audio,
                "vision_source": vsrc, "audio_source": asrc,
            }
            #: 三态原值 —— 编辑表单要凭它回填（行为值反推不出"用户选了哪个"）。
            row["capability_modes"] = modes
        except Exception as exc:                                # noqa: BLE001
            # 能力读不出来不该让整页读不出来；但也不许装作"纯文本"
            # （读不到 ≠ 0），这一格不出现，界面就不显示 chips。
            print("[model_configs] capability computation failed (%s: %s) - capability not shown for this entry"
                  % (type(exc).__name__, exc))
        by_card[card].append(row)
    cards = []
    for cid, label, provider_dir in CARDS:
        rows = sorted(by_card[cid], key=lambda r: r.get("created_at") or 0)
        for i, r in enumerate(rows):                 # 卡内序号，界面用
            r["index"] = i
        modes = [{"id": str(m.get("id") or ""),
                  "label": str(m.get("label") or ""),
                  "base_url": str(m.get("base_url") or ""),
                  "model": str(m.get("model") or ""),
                  "hint": str(m.get("hint") or ""),
                  "note": str(m.get("note") or "")}
                 for m in modes_of(cid)]
        cards.append({
            "id": cid, "label": label, "provider": provider_dir,
            #: 这张卡的全部计费方式。少于 2 条时界面不显示切换控件。
            "modes": modes,
            "configs": rows, "count": len(rows),
            "is_default_card": any(r["is_default"] for r in rows),
        })
    return {
        "cards": cards,
        "default": led["default"],
        "max_per_card": MAX_PER_CARD,
        #: 三条上限由后端给 —— 前端不自己写死（写死就是第二份真相源）。
        "max_name": MAX_NAME, "max_model": MAX_MODEL, "max_url": MAX_URL,
        "window_min": WINDOW_MIN, "window_max": WINDOW_MAX,
        "seeded_at": led["seeded_at"],
        #: 卡片表里认不出来、因而渲染不出来的行数。不是 0 就该出声
        #:   （跑了/坏了都得说；这里同理 —— "有几条看不见"是有用的事实）。
        "orphan_count": _orphan_count(led),
    }


def _orphan_count(led: dict) -> int:
    """账本里渲染不出来的行数 —— 卡片表里认不出那张卡的那些。

    它不是 0 就该出声（跑过了要说、有东西看不见也要说）。
    """
    return sum(1 for e in (led.get("configs") or {}).values()
               if e.get("card") not in CARD_PROVIDER)


# ----------------------------------------------------------------------
# 生效链：配置条目 -> 一个能跑的 provider 实例
# ----------------------------------------------------------------------
#
# 落点只有一处（`PipelineScheduler.initialize()` —— 它自己的 docstring
#    写着「这里是"框架启动了"的唯一一处」）：
#    两个入口（`main.py` / `web/server.py`）与 `/api/restart` 全都只调它
#写两处 = 迟早漏一处。

def _model_cfg_of(entry: dict, cid: str) -> dict:
    """条目 → `build_provider` 的那个 `config["model"]` 段（一处定义）。

    留空 = 不写这一格（不是写空串）—— 写了空串会盖掉 manifest 里
    那家自带的地址（`build_provider` 是 `model_cfg.get("base_url", 兜底)`，
    键在就轮不到兜底）。老 `config.yaml` 的 anthropic 那条正是留空。
    """
    model = (_env_override(cid, "CRANNIA_MODEL")
             or str(entry.get("model") or "").strip())
    #: 地址三层：环境变量 > 这一条自己填的 > 所选计费方式的默认地址。
    #:   最后那层是"套餐换了地址"的落点 —— 用户不用手抄一遍。
    base_url = (_env_override(cid, "CRANNIA_BASE_URL")
                or str(entry.get("base_url") or "")
                or str(mode_of(entry).get("base_url") or ""))
    model_cfg: dict = {"model_name": model, "api_key": api_for(cid)}
    if base_url:
        model_cfg["base_url"] = base_url
    if isinstance(entry.get("headers"), dict) and entry["headers"]:
        #: 账本可以被手改。坏头不许让整条配置装不上（同 `capability_modes`
        #:   那条方向），但也不许静默当没写：出声，然后这一次不带请求头。
        try:
            clean_headers = headers_of(entry["headers"])
        except ModelConfigError as exc:
            print("[model_configs] config entry '%s' has an invalid header (%s) - "
                  "this request goes out without custom headers"
                  % (cid, exc))
        else:
            if clean_headers:
                model_cfg["headers"] = clean_headers
    if entry.get("window"):
        model_cfg["context_window"] = entry["window"]
    #: 三态覆盖 → `build_provider` 认得的那两个键。
    #:   `auto` 不写（= 让查表那一层说话，与没写这一格逐字同义）；
    #:   `on`/`off` 映射成真布尔，比表高（`_capability` 的 ① 层）。
    modes = capability_modes(entry)
    declared = {_CAP_MODEL_KEY[k]: modes[k] == "on"
                for k in CAP_KEYS if modes[k] != "auto"}
    if declared:
        model_cfg.update(declared)
        #: 来源标签要跟着值走 —— 否则界面上会写"声明(config.yaml)"，
        #:   而用户是在端配置页勾的。
        model_cfg["capability_source"] = "声明(本配置)"
    return model_cfg


def _dirname_model(cid: str):
    """条目 → `(目录名, 模型名)`；缺任一，`(None, 原因)`。纯函数。"""
    entry = get(cid)
    if not entry:
        return None, "没有这条配置"
    dirname = provider_dir_for(entry)
    if not dirname:
        return None, "这张卡不认识（%r）" % entry.get("card")
    if not str(entry.get("model") or "").strip():
        return None, "这条没填模型名"
    return dirname, None


def instance_for(cid: str, *, fallback=None, say: bool = False):
    """某一段对话要用的那个 provider 实例。

    与 :func:`provider_for` 的差别只有它注册什么：
      · `provider_for` = 「默认启用那条」的路（开机时接一次）：它还要
        登记目录名那份元数据、并把目录名别名挂上（`ensure_provider`
        按目录名解析，见 `core/group_dispatch.py`）。
      · `instance_for` = 「这一段对话冻的那条」的路（每轮都可能问到）：
        只注册在 `cid` 下。

    它绝不能挂目录名别名，也不能写目录元数据 —— 那是"谁赢看运气"：
      `gpt` 与「其他」两张卡都映射到 `openai` 目录（见 `CARDS`），
      而"这一段对话用的那条"本来就可能不是默认那条，让它去改
      `_read_models` 与 `/api/status` 读的那一份，就是把「当前默认」说成一个
      别的会话正在用的东西（标签在说谎）。
别名与元数据只有一个主人：默认那条（`provider_for` 与
      `scheduler._apply_configured_model`）。

    进程内缓存（`_INSTANCES`，按 `updated_at` 失效）—— 轮首每轮都问，
      不缓存就是每轮一次 `import` + 构造。

    *say* 只在用户显式改这一段对话的模型时打开（那时该出声，
    同改档那条：改档 = 一次冷启动且要出声）；轮首那条路不开，
    否则每一轮都打一行。
    """
    entry = get(cid)
    if not entry:
        return fallback
    dirname, why = _dirname_model(cid)
    if not dirname:
        if say:
            print(f"[model_configs] config entry '{cid}' unusable: {why}")
        return fallback

    stamp = float(entry.get("updated_at") or 0)
    hit = _INSTANCES.get(cid)
    if hit and hit[0] == stamp:
        return hit[1]

    try:
        from bus.loaders.provider_loader import build_provider
        instance, derived = build_provider(PROVIDERS_DIR / dirname,
                                           {"model": _model_cfg_of(entry, cid)})
    except Exception as exc:                                    # noqa: BLE001
        print(f"[model_configs] config entry '{cid}' failed to load ({type(exc).__name__}: {exc}) - this session keeps the original model")
        return fallback

    from bus.registry import register_provider
    register_provider(cid, instance)
    _INSTANCES[cid] = (stamp, instance)
    if say:
        print(f"[model_configs] this session now uses: {entry.get('name')} ({dirname} / {entry.get('model')} / window {derived.get('window_tokens')} source {derived.get('window_source')})")
    return instance


def find_by_ref(text: str) -> dict | None:
    """按用户看得见的东西找一条配置 —— 配置名 或 id。找不到 / 撞名，`None`。

    用途：`/model <名字>` 与界面那一族（用户手上只有配置名称，
      `m3f8a1c2` 这种 id 他记不住）。
    撞名一律不算数（回 `None`）—— 每张卡各允许 10 条，而名字是用户
      自己起的，两张卡各有一条「我的中转站」是完全现实的。
      此时"挑第一条"就是静默指错（两个身份塌成一个）。
调用方拿 `None` 去报错并列出候选（拒绝要带路线）。
    匹配是宽松的（去空白 + 忽略大小写）：用户打的是名字，不是主键。
    """
    q = str(text or "").strip()
    if not q:
        return None
    led = _snapshot()
    hit = led["configs"].get(q)
    if hit:
        return dict(hit)
    low = q.lower()
    same = [dict(e) for e in led["configs"].values()
            if str(e.get("name") or "").strip().lower() == low]
    return same[0] if len(same) == 1 else None


def name_clashes(text: str) -> list:
    """这个引用撞了几条（`find_by_ref` 回 `None` 时用它把候选列出来）。

    分开一个函数是因为两种"找不到"要给两句不同的话：
      "没这个名字"，列全部；"撞名了"，列撞的那几条（让用户改掉其中一个）。
    """
    low = str(text or "").strip().lower()
    if not low:
        return []
    return [dict(e) for e in _snapshot()["configs"].values()
            if str(e.get("name") or "").strip().lower() == low]


def list_names() -> list:
    """`[(配置名, id, 卡片显示名, 模型名)]` —— `/model` 与设置页那两个下拉用它。

    它不是"全部条目"的另一个真相源：就是上面那个账本的一张视图，
      排序确定（卡序 + 卡内建序），界面/命令两处都不许自己再排一遍。
    """
    led = _snapshot()
    rows = []
    for card, label, _dir in CARDS:
        for e in sorted((e for e in led["configs"].values()
                         if e.get("card") == card),
                        key=lambda e: e.get("created_at") or 0):
            rows.append((e.get("name") or "", e.get("id") or "", label,
                         e.get("model") or ""))
    return rows


def names_payload() -> list:
    """`list_names()` 的字典视图 —— 界面那一族下拉框唯一该用的形状。

    回 `[{id, name, card_label, model}]`（不是一串裸 id）：界面上要显示
      "人认得的名字"，只给 id 的话用户看到的是 `m3f8a1c2`。
    只有这一份映射：设置页的子 agent 下拉、群成员的模型下拉都走它
      （两处各写一遍 `for name, cid, label, model in ...` 就是会各自漂）。
    """
    return [{"id": cid, "name": name or cid, "card_label": label, "model": model}
            for name, cid, label, model in list_names()]


#: 配置条目 id 的形状（`new_id()` 铸的就是它）。只此一处认这个形状 ——
#: `group_dispatch` 等处不许自己写正则（换形状时改一处）。
_ID_RE = re.compile(r"^m[0-9a-f]{8}$")


def is_id(value) -> bool:
    """这个值长得像一条配置条目的 id 吗（不保证它存在）。"""
    return bool(_ID_RE.match(str(value or "").strip()))


def provider_for(cid: str, *, fallback=None):
    """把「默认启用」那条配置接成这一进程在用的 provider。

    失败一律回 `fallback`（fail-open）—— 三条"失败"的路
      （没有这条 / 卡片不认识 / 装不上）合成一条，因为下游只有一种反应：
      退回 `config.yaml` 那个模型。分成三种回法就是三处要各自维护的分支。

    注册两个名字：
      · `cid`（`m`+8 位）—— 框架按它取实例（`get_provider(cid)`）；
      · 目录名 —— 只在它是「默认启用」那条时挂（`ensure_provider` 按目录名
        解析，见 `core/group_dispatch.py`；不挂别名的话，群成员 / 子 agent 会
        静默退回老 `config.yaml` 的模型，而用户看不出来）。
        必须是"只有默认那条" —— `gpt` 与「其他」两张卡**都映射到
        `openai` 目录**（`CARDS` 那张表），两条都挂别名的话"谁赢"就是
        最后一次注册的，那是运气不是判据。

    元数据登记在目录名下（不是 cid）—— `web/server.py::_read_models`
       按它列模型目录，多出 cid 键会让老页面凭空长出几张假卡片。
       登记的是条目生效后的值（窗口 / 模型名），这正是
       「显示的与使用的必须同源」。

    构造那一段与 `instance_for` 共用 `_model_cfg_of`
      （两处各拼一次 `model_cfg` 就是那个"加了 base_url 忘了加 window"的形状）。
      差别仍然只在注册什么，理由见 `instance_for` 的 docstring。
    """
    entry = get(cid)
    if not entry:
        return fallback
    dirname = provider_dir_for(entry)
    model = str(entry.get("model") or "").strip()
    if not dirname or not model:
        print(f"[model_configs] config entry '{cid}' has no card or model name - falling back to original model")
        return fallback

    try:
        from bus.loaders.provider_loader import build_provider
        instance, derived = build_provider(PROVIDERS_DIR / dirname,
                                           {"model": _model_cfg_of(entry, cid)})
    except Exception as exc:                                    # noqa: BLE001
        print(f"[model_configs] config entry '{cid}' failed to load ({type(exc).__name__}: {exc}) - falling back to config.yaml model")
        return fallback

    from bus.registry import register_provider, register_provider_metadata
    register_provider(cid, instance)
    register_provider_metadata(dirname, _metadata_of(entry, derived))
    if default_id() == cid:
        register_provider(dirname, instance)
    _INSTANCES[cid] = (float(entry.get("updated_at") or 0), instance)
    print(f"[model_configs] active: {entry.get('name')} ({dirname} / {model} / window {derived.get('window_tokens')} source {derived.get('window_source')})")
    return instance


def preflight(cid: str) -> str:
    """只试装、不注册：这条配置今天装得上吗？回 `""` = 装得上，否则回一句人话。

    为什么非要有它：`设为默认` 原来只写账本，装不上时（比如 Anthropic
      那一侧的 SDK 没装、或者卡片的目录被删了）界面上照样回一句成功，
      而失败只躺在日志里，用户看到的是"设了没反应"（标签在说谎）。
先试装、装得上才落盘（同 `skill_factory` 那条"先体检、后落盘"）。

    它不注册任何东西（区别于 `provider_for`）—— 探路不该留下脚印。
    它不联网：`build_provider` 只 import + 构造。
    """
    entry = get(cid)
    if not entry:
        return "没有这条配置"
    dirname, why = _dirname_model(cid)
    if not dirname:
        return why
    cfg = _model_cfg_of(entry, cid)
    try:
        from bus.loaders.provider_loader import build_provider
        build_provider(PROVIDERS_DIR / dirname, {"model": cfg})
    except Exception as exc:                                    # noqa: BLE001
        return "%s: %s" % (type(exc).__name__, exc)
    return ""


def _metadata_of(entry: dict, derived: dict) -> dict:
    """给注册表的那份元数据（形状与 `load_provider` 那一份对齐）。

    加了三格 `model_config*` / `model` —— 老页面与 `/api/status` 靠它们
    说清"现在用的是哪一条配置"，而不是只有 provider 目录名。
    """
    mf = derived.get("manifest_cfg") or {}
    man = derived.get("manifest") or {}
    return {
        "name": derived.get("name") or "",
        "api_mode": mf.get("api_mode", "openai_compat"),
        "description": man.get("description", ""),
        "version": man.get("version", "0.1.0"),
        "default_model": mf.get("default_model", ""),
        "base_url": (entry.get("base_url")
                     or str(mode_of(entry).get("base_url") or "")
                     or mf.get("base_url", "")),
        "context_window": derived.get("window_tokens"),
        "window_source": derived.get("window_source"),
        "supports_function_calling": mf.get("supports_function_calling", True),
        "supports_streaming": mf.get("supports_streaming", True),
        # 端配置页换模型时能力跟着模型走 ——
        #   只有 `supports_vision` 且 `_model_cfg_of` 不传能力键时，它永远是
        #   默认 True；`supports_audio` 则根本进不了元数据。
        #   `build_provider` 会按 `(provider_dir, model_name)` 查能力表。
        "supports_vision": derived.get("supports_vision"),
        "supports_vision_source": derived.get("supports_vision_source"),
        "supports_audio": derived.get("supports_audio"),
        "supports_audio_source": derived.get("supports_audio_source"),
        "supports_thinking": mf.get("supports_thinking", False),
        "max_output_tokens": derived.get("max_output_tokens"),
        # 这三格让界面能显示"正在用哪条配置"
        "model_config": entry.get("id"),
        "model_config_name": entry.get("name"),
        "model": derived.get("model_name"),
    }


def active_summary() -> dict:
    """现在生效的那条配置 —— 给 `/api/status` 那一族显示用。

    没有默认条目，回 `{}`，调用方照旧显示 `config.yaml` 那两个值
      （读不到不等于 0，这里"没有"与"有但是空的"分得开）。
    """
    cid = default_id()
    entry = get(cid)
    if not entry:
        return {}
    return {
        "id": cid,
        "name": entry.get("name") or "",
        "model": entry.get("model") or "",
        "provider": provider_dir_for(entry),
        "card": entry.get("card") or "",
        "mode": str(mode_of(entry).get("id") or ""),
        "window": entry.get("window"),
    }


def reset_for_tests() -> None:
    """清内存缓存。不碰磁盘、也不播种（同 `groups.reset_for_tests`）。

    置成空账本而不是 `None` —— 置 `None` 会让下一次 `_snapshot()` 去
    `load()`，而 `load()` 在真实 cwd 下会播种，于是测试读到开发机上的
    `config.yaml`（测试不许继承开发机的状态）。
    """
    global _cache, _creds
    with _LOCK:
        _cache = _empty()
        _creds = {}
        # 实例缓存也要清：它是按 `updated_at` 失效的，而测试里
        #   两条用例可能铸出同一个 cid（同一个 `Math.random` 种子不会，
        #   但 `reset_for_tests` 之后重播的同一份夹具会），不清就会拿到
        #   上一条用例那个装着别的 key 的实例，而它看起来是对的。
        _INSTANCES.clear()
