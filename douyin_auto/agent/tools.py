"""智能体能调用的"工具"：查账号、跑任务、看状态、停止。

这一层是自然语言和本项目实际能力之间的桥：
    「随机控制几台账号给这个抖音号的最新作品点赞收藏评论」
        → run_task(target="某个抖音号", actions=["like","collect","comment"],
                   accounts="random:3", count=1)
        → 依次切账号执行现有流程（搜索 → 进主页 → 取作品 → 点赞/收藏/评论）
"""

from __future__ import annotations

import os
import random
import re
import time
from typing import Any

# ★ v1.0.24：登录账号系统（软件账号，不是抖音操作号）。
#   工具里的权限判定全部走这里：不能绕开"当前登录身份"。
from .. import users as users_mod

# ------------------------------------------------------------
#  给 LLM 看的工具说明（OpenAI / DeepSeek 的 function calling 格式）
# ------------------------------------------------------------
TOOLS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "presets",
            "description": (
                "任务预设（配方）：把「哪些操作号 × 哪些目标 × 哪些动作 × 几条 × 顺序」存下来，一键运行。"
                "用户说「把这套存成预设 xxx / 跑预设 xxx / 有哪些预设 / 删掉预设 xxx」时用它。"
                "（常用问题里也可以直接写预设名，用户说「跑预设xxx」就用 action=run。）"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["list", "save", "run", "delete"],
                        "description": "list=看有哪些；save=保存一条；run=运行；delete=删除",
                    },
                    "name": {"type": "string", "description": "预设名（run/delete 时也可以填序号 1/2/3）"},
                    "accounts": {
                        "type": "string",
                        "description": "save 时：操作号集合，all / random:3 / 1,3,5 / 第2个 / 昵称",
                    },
                    "targets": {
                        "type": "string",
                        "description": "save 时：目标集合，all / random:2 / 1,3 / 昵称 / 抖音号 / 链接",
                    },
                    "actions": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "save 时：[like, collect, comment]",
                    },
                    "count": {"type": "integer", "description": "save 时：每个目标处理几条作品"},
                    "mode": {
                        "type": "string",
                        "enum": ["sequential", "parallel"],
                        "description": "save 时：sequential=依次 / parallel=并行多窗口",
                    },
                    "max_parallel": {"type": "integer", "description": "save 时：并行同时开几个窗口"},
                    "browse": {"type": "boolean", "description": "save 时：true = 只浏览不互动"},
                    "stay_seconds": {"type": "integer", "description": "save 时：只浏览时停留多少秒"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "trash",
            "description": (
                "**回收站**：查看 / 恢复 / 彻底删除账号。"
                "用户说「看看回收站 / 把删掉的号恢复回来 / 彻底删掉回收站里的某个号 / 清空回收站」时用它。"
                "注意：delete_account 现在是「移入回收站」，可以恢复；purge 才是彻底删除。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["list", "restore", "purge", "purge_all"],
                        "description": "list=看回收站；restore=恢复；purge=彻底删除某个；purge_all=清空回收站",
                    },
                    "which": {"type": "string", "description": "账号昵称 / id / 序号（restore、purge 时用）"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "dashboard",
            "description": (
                "查看/刷新**数据面板**：统计每个操作号今天点赞、收藏、评论、**推荐**了多少次，"
                "以及每个目标号被点赞/收藏/评论/**推荐**了多少条作品。"
                "用户说「看看数据面板 / 今天做了多少 / 统计一下 / 刷新一下面板」时用它。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "day": {"type": "string", "description": "要统计的日期 YYYY-MM-DD，不填=今天"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_update",
            "description": (
                "检查软件有没有新版本（从服务器读版本信息）。"
                "用户说「检查更新 / 有没有新版本 / 升级一下」时用它。"
                "apply=true 时会真的下载并更新（只替换程序，账号、目标库、常用问题、"
                "评论素材、设置都会保留）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "apply": {
                        "type": "boolean",
                        "description": "true=检查到新版本就直接更新（用户明确说「更新吧/升级」时才用）",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_accounts",
            "description": (
                "列出本地账号库里已经登录过的所有抖音账号：账号 id、昵称、是否有登录态、"
                "已运行次数、上次结果。选择要操作哪些账号之前先看这个。"
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_account",
            "description": (
                "添加一个新的抖音账号：会创建一个新的独立账号空间并打开 Chrome 窗口，"
                "让用户用抖音 App 扫码登录；登录成功后昵称会自动记进账号库。"
                "用户说“添加账号 / 登录新账号 / 扫码登录 / 再加一个号”时调用它。"
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_account",
            "description": (
                "从账号库里删除一个抖音账号（连同它的登录态和该账号的处理记录一起删掉，不可恢复）。"
                "用户说“删除账号 / 删掉那个号 / 不要这个账号了”时调用它。"
                "删除前必须先用 list_accounts 确认账号 id 或昵称；一次只删一个，"
                "并在删除后用中文告诉用户删掉了哪个。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "account": {
                        "type": "string",
                        "description": "要删除的账号：账号 id（如 acc-demo-0001）或昵称（如 示例账号）",
                    },
                },
                "required": ["account"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_questions",
            "description": "列出对话框下方那些「常用问题」按钮（用户说“常用问题有哪些”时用）。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_question",
            "description": (
                "给对话框下方**增加一条常用问题**（一键填入的小按钮）。"
                "用户说“把这句话加到常用问题 / 加个快捷问题”时用它。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "要加的那句话"},
                    "index": {"type": "integer", "description": "插到第几条（1 开始），不填就加在最后"},
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_question",
            "description": "修改一条已有的常用问题（把某条改写成另一句话）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "which": {"type": "string", "description": "改哪一条：序号（1 开始）或原来的文字"},
                    "text": {"type": "string", "description": "改成什么"},
                },
                "required": ["which", "text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_question",
            "description": "删掉一条常用问题。",
            "parameters": {
                "type": "object",
                "properties": {
                    "which": {"type": "string", "description": "删哪一条：序号（1 开始）或原来的文字"},
                },
                "required": ["which"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "account_flag",
            "description": (
                "查看 / 解除 / 手动打上账号标记。★ v1.5.5 起有三类**互相独立**的标记，"
                "★ v1.0.15 又加了第四类："
                "search_blocked=「搜索不可用（502）」（连续两次搜索抖音号都撞 502 时自动打，"
                "需要搜索的任务会跳过它）；login_expired=「登录已失效」（跑任务发现没登录时自动打）；"
                "need_captcha=「需要验证码」（★ 评论时弹出验证码时自动打，这个账号需要人工处理后再用，"
                "控制台账号行会显示「⚠ 需要验证码」并给一个「⚠ 清除验证码提醒」按钮）；"
                "like_blocked=「点赞收藏受限」（★ v1.0.15：点赞/收藏连续失败 或 页面出现"
                "「操作频繁/请稍后再试/点赞失败/无法点赞/账号异常/被限制」这类文案时自动打；"
                "控制台账号行会显示「⚠ 点赞收藏受限」并给一个「⚠ 清除点赞限制提醒」按钮；"
                "带它的账号跑任务时**跳过点赞与收藏**，**评论照常**；某次点赞/收藏成功会自动清除）。"
                "用户说「解除搜索限制 / 这个号可以搜索了 / 哪些号不能搜索 / 清掉搜索不可用的标记」→ flag=search_blocked；"
                "说「哪个号需要验证码 / 清掉验证码提醒 / 这个号验证码过了」→ flag=need_captcha；"
                "说「哪个号登录失效了 / 清掉登录失效标记」→ flag=login_expired；"
                "说「哪个号点赞被限制了 / 点赞封禁 / 清掉点赞限制 / 解除点赞限制」→ flag=like_blocked。"
                "action=list 列出被标记的；action=clear 解除（account 填 id/昵称/序号，不填=全部解除）；"
                "action=set 手动标记（一般不用）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["list", "clear", "set"],
                        "description": "要做什么，默认 list",
                    },
                    "flag": {
                        "type": "string",
                        "enum": ["search_blocked", "login_expired", "need_captcha", "like_blocked"],
                        "description": "要操作哪个标记，默认 search_blocked",
                    },
                    "account": {
                        "type": "string",
                        "description": "账号 id / 昵称 / 序号（如 '2'）；clear/set 时不填 = 全部账号",
                    },
                    "reason": {"type": "string", "description": "set 时写的原因（可选）"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_targets",
            "description": (
                "列出「目标账号库」：就是要操作谁的作品的那些抖音号（昵称/抖音号/主页链接/头像）。"
                "用户说「目标账号有哪些 / 我加过哪些目标」时用它。"
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_target",
            "description": (
                "把一个抖音号 / 主页链接 / 昵称**存进目标账号库**（会打开浏览器搜一下，把昵称、头像、"
                "主页链接记下来），以后在控制台里直接选它就行。用户说「把这个号加进目标 / 收藏这个目标」时用它。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": (
                            "抖音号、主页链接、短链或昵称。可以一次给好几个（逗号/顿号分隔），"
                            "程序会逐个加完，不用逐条确认。"
                        ),
                    },
                    "quick": {
                        "type": "boolean",
                        "description": "true=只把抖音号记下来、不开浏览器抓头像（嫌慢/嫌麻烦时用）",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_target",
            "description": (
                "从目标账号库里删掉目标（只删记录，不影响对方账号）。"
                "★ 支持**多选/批量**和**按序号**：target 可以是"
                "「昵称 / 抖音号 / 主页链接 / id」、「第2个」「3号」「#3」这样的序号、"
                "用逗号/顿号分隔的一串（例如 \"1,3,5\" 或 \"张三、李四\"）、"
                "或者 all/全部（**清空目标库**）。用户说「把选中的 5 个目标都删了 / 删掉第2和第3个 / 清空目标库」时用它。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {
                        "type": "string",
                        "description": "要删的目标：昵称 / 抖音号 / 主页链接 / id / 序号（第2个、3号、#3）/ 多个用逗号隔开 / all",
                    },
                },
                "required": ["target"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pin_target",
            "description": (
                "★ v1.5.5：把目标账号库里的目标**置顶 / 取消置顶**（pin_target）。"
                "置顶的目标会排到目标库**最前面**（控制台显示 📌 和金黄色昵称），"
                "跑任务（run_task / auto_all / 预设）时会**优先**操作它。"
                "用户说「把 xx 置顶 / 这个目标排到第一个 / 优先操作这个号 / 取消置顶 / 置顶第2个」时用它。"
                "target 支持昵称 / 抖音号 / 主页链接 / id / 序号（第2个、3号、#3）/ 多个用逗号隔开 / all。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {
                        "type": "string",
                        "description": "要置顶的目标：昵称 / 抖音号 / 主页链接 / id / 序号 / 多个用逗号隔开 / all",
                    },
                    "pinned": {
                        "type": "boolean",
                        "description": "true=置顶（默认），false=取消置顶",
                    },
                },
                "required": ["target"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "rename_account",
            "description": (
                "给账号库里的账号**改名**（只改显示昵称，登录态和处理记录都不动）。"
                "用户说「把梅子好物改名叫梅子 / 这个号名字写错了改一下 / 重命名这个账号」时用它。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "account": {"type": "string", "description": "要改名的账号：id / 昵称 / 序号（第2个）"},
                    "nickname": {"type": "string", "description": "新的昵称"},
                },
                "required": ["account", "nickname"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "login_account",
            "description": (
                "★ v1.5.4：给账号库里**已有的**账号「重新登录 / 刷新登录态」——"
                "会打开这个账号自己的 Chrome 窗口并弹出二维码，让用户用抖音 App 扫码。"
                "用户说「某某号掉线了 / 登录失效了 / 重新登录一下 / 重新扫码 / 刷新登录状态 / 扫一下码」时用它。"
                "（和 add_account 的区别：add_account 是**加一个新号**，login_account 是修**已有号**的登录态。）"
                "跑任务时如果某个账号登录态失效，程序会自动给它打「登录已失效」标记并提示，"
                "用户点这个工具或控制台上的「🔑 重新登录」就能刷新；扫码成功后标记会自动清除。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "account": {"type": "string", "description": "要重新登录的账号：id / 昵称 / 序号（第2个）"},
                },
                "required": ["account"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "identify_account",
            "description": (
                "重新识别某个账号的昵称（用于账号显示成「待识别」时补上名字）。"
                "会打开这个账号的浏览器看一眼当前登录身份，然后把昵称写进账号库。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "account": {"type": "string", "description": "账号 id 或昵称；不填就识别全部账号"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browse",
            "description": (
                "让账号去某个页面**停留 N 秒**（养号/观看）：只浏览、不点赞不收藏不评论。"
                "如果停在作品页上，默认会**先把这条视频完整看完**再继续停留。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "where": {
                        "type": "string",
                        "description": (
                            "去哪儿，支持这几种："
                            "following=关注流（停在正在播的那条上跟着看）；"
                            "first_work=关注流里的第一个作品（点进去完整观看）；"
                            "home=首页推荐流；"
                            "对方抖音号 / 主页链接 = 停在对方主页；"
                            "作品链接（/video/xxx 或 /note/xxx）= 停在这条作品上完整观看。"
                            "用户说「看关注的第一个视频 / 完整观看某个视频」就用 first_work 或直接给作品链接。"
                        ),
                    },
                    "accounts": {
                        "type": "string",
                        "description": "'all' / 'random:N' / 账号 id 或昵称（逗号分隔），默认 all",
                    },
                    "seconds": {"type": "integer", "description": "每个账号停留多少秒，默认 60"},
                    "scroll": {"type": "boolean", "description": "停留期间要不要缓慢滚动，默认 true"},
                    "finish": {"type": "boolean", "description": "停在作品上时是否先完整看完，默认 true"},
                    "mode": {
                        "type": "string",
                        "enum": ["sequential", "parallel"],
                        "description": "多个账号是依次去还是同时去，默认 sequential",
                    },
                    "max_parallel": {"type": "integer", "description": "同时最多几个浏览器窗口，默认 3"},
                },
                "required": ["where"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_console",
            "description": (
                "就像「看一眼控制台」：返回账号库、当前任务状态、当前的设置（作品来源、条数、"
                "动作、延迟等）和最近几行运行日志。用户问「现在什么情况/控制台什么样/设置是多少」时用它。"
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_logs",
            "description": "读最近 N 行运行日志（排查为什么失败时很有用）。",
            "parameters": {
                "type": "object",
                "properties": {"lines": {"type": "integer", "description": "要读多少行，默认 60，最多 300"}},
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_settings",
            "description": (
                "修改项目设置（写回 config.yaml 并立刻生效）。改之前先用 get_console 或 list_accounts 看看现状。"
                "常用键：actions.max_videos（每个账号处理几条）、actions.like/collect/comment（开关动作）、"
                "delays.watch_min / delays.watch_max（进作品后先看多久，秒）、"
                "delays.between_actions_min / delays.between_actions_max（动作间隔，秒）、"
                "delays.reverify_after（做完多久复查）、target.skip_pinned（是否跳过置顶作品）、"
                "actions.verify_wait_seconds（遇到短信验证等多久）、login.timeout_seconds（等扫码的秒数）、"
                "**actions.gap_unit（second=秒 / minute=分钟）、actions.gap_min、actions.gap_max**"
                "（每条作品之后、回大厅闲逛的随机间隔；分钟模式填分钟数，例如"
                "「每两个作品之间随机等 2 到 5 分钟」→ gap_unit=minute, gap_min=2, gap_max=5）、"
                "**分动作「前置观看时长」（v1.5.2）：actions.pre_like_min、actions.pre_like_max、"
                "actions.pre_collect_min、actions.pre_collect_max、actions.pre_comment_min、"
                "actions.pre_comment_max（点赞/收藏/评论之前各自先观看多久）+ "
                "actions.pre_wait_unit（second=秒 / minute=分钟，三行共用；分钟模式可填 0.3）**"
                "（用户说「点赞前看 1 分钟、收藏前看 30 秒」就是这三个字段 + 单位；"
                "简写：actions.pre_wait=20 → 三个动作都看 20 <当前单位>）、"
                "**browser.low_memory**（true=省内存模式：不加载图片/禁GPU/禁扩展，适合并行多开时内存紧张；"
                "不影响点赞/收藏/评论，只是页面看起来是空图）、"
                "**browser.use_gpu（v1.5.3）**（true=使用 GPU 加速：启动 Chrome 时去掉 --disable-gpu 并加 "
                "--ignore-gpu-blocklist/--enable-gpu-rasterization/--enable-zero-copy/--use-angle=d3d11；"
                "⚠ 它省的是 **CPU 渲染负担**、**不会降低内存**，想省内存要用 browser.low_memory；"
                "两者**互斥**：写 true 时程序会自动把 low_memory 关掉，反过来也一样）、"
                "**搜索前预热浏览（v1.5.3）**：actions.prebrowse_enabled（默认 true）、actions.prebrowse_min、"
                "actions.prebrowse_max、actions.prebrowse_unit（second/minute）"
                "（用户说「搜索前先刷 1 分钟推荐页 / 搜目标之前先浏览一会儿推荐页」→ "
                "prebrowse_enabled=true、prebrowse_unit=\"minute\"、prebrowse_min=1、prebrowse_max=1；"
                "说「搜索前别刷推荐页 / 直接搜」→ prebrowse_enabled=false）、"
                "**actions.quality_sd（v1.5.3）**（true=每次观看视频尽力切到「标清」，默认 true）、"
                "**actions.mute_by_default（v1.5.3）**（true=视频自动静音播放，默认 true）、"
                "**actions.captcha_wait_seconds（v1.5.7）**（检测到验证码时**不关页面**、停在验证码页面"
                "等你手动输入的秒数，默认 120；0 = 不等待（立刻关页面 + 中止该账号，等同旧行为）；"
                "用户说「验证码等我 3 分钟」→ 180、「验证码等我 1 分钟」→ 60）、"
                "**actions.captcha_keep_page（v1.5.7）**（true=等待期间保持页面原样、不做任何点击/滑动）、"
                "**actions.captcha_popup_interval（★ v1.5.10）**（命中**滑块验证码**的那个账号每隔多少秒"
                "弹一次提醒窗口，默认 20；用户说「验证码每 30 秒提醒一次」→ 30）、"
                "**actions.captcha_popup_max（★ v1.5.10）**（最多弹几次就停，默认 3；0 = 完全不弹；"
                "用户说「最多提醒 5 次」→ 5、「别弹了」→ 0）。"
                "这两个只影响**弹窗提醒**：只弹触发验证码的那个账号，验证通过立刻停，"
                "account 上的 need_captcha 标记与 captcha_wait_seconds 的老逻辑都不变。"
                "**actions.recommend_scroll_seconds**（推荐页浏览时每多少秒向下滑动一条，默认 30）、"
                "**actions.recommend_click_enabled**（推荐功能唯一开关；勾选后 = 每个作品"
                "「关闭自动连播 → 等 N 秒 → 按 P 推荐 → 点赞/收藏/评论（按视频最右侧竖排图标）」）、"
                "**actions.recommend_press_wait（★ v1.0.2）**（按 P 推荐之前先等多少秒，默认 5，"
                "用户说「推荐前等 8 秒」→ 8）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "changes": {
                        "type": "object",
                        "description": (
                            "要改的项，例如 {\"actions.max_videos\": 3, \"delays.watch_min\": 8}、"
                            "{\"actions.gap_unit\": \"minute\", \"actions.gap_min\": 2, \"actions.gap_max\": 5}、"
                            "{\"browser.low_memory\": true}"
                        ),
                    },
                },
                "required": ["changes"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "schedule",
            "description": (
                "**定时运行 / 开机自启 / 起止时间**（用 Windows 任务计划实现，关掉软件也能到点自动跑）。"
                "一条计划 = 到点自动跑某个「任务预设」：name（计划名）、preset（预设名）、"
                "start（HH:MM 开始）、stop（HH:MM 自动停止，可空）、days（[0-6]，0=周一；空/daily=每天）、"
                "enabled、autostart_on_boot（开机自启）。"
                "用户说「明天早上九点自动启动项目，用预设A；下午六点自动关闭」→ 用 action=save。"
                "改完/删完会自动同步 Windows 任务计划（schtasks），结果写进 data/schedule_log.jsonl。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["list", "save", "delete", "enable", "disable", "run_now", "log"],
                        "description": "list=看计划；save=新增/改一条；delete=删；enable/disable=启停；run_now=立刻跑一次；log=看最近执行记录",
                    },
                    "name": {"type": "string", "description": "计划名（delete/enable/disable/run_now 也可以填序号 1/2/3）"},
                    "preset": {"type": "string", "description": "save 时：跑哪个预设（预设名）"},
                    "start": {"type": "string", "description": "save 时：开始时间 HH:MM，例如 09:00"},
                    "stop": {"type": "string", "description": "save 时：结束时间 HH:MM（到点自动停止），不填=不管"},
                    "days": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": "save 时：星期 [0..6]，0=周一…6=周日；空数组或 daily = 每天",
                    },
                    "enabled": {"type": "boolean", "description": "save 时：是否启用，默认 true"},
                    "autostart_on_boot": {"type": "boolean", "description": "save 时：是否开机自启，默认 false"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_task",
            "description": (
                "让指定的一批账号，对目标用户的作品执行 点赞/收藏/评论。"
                "会自动：按抖音号搜索或按主页链接打开目标 → 进入他的个人主页 → "
                "取前 count 条作品 → 逐条 点赞/收藏/评论（每条之间会自动停留、间隔、复查）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {
                        "type": "string",
                        "description": (
                            "目标：抖音号、对方主页链接、短链、作品链接或昵称；"
                            "如果要处理“关注流里第一个作者的作品”，就填 following"
                        ),
                    },
                    "actions": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["like", "collect", "comment"]},
                        "description": "要执行的动作：like=点赞，collect=收藏，comment=评论",
                    },
                    "accounts": {
                        "type": "string",
                        "description": (
                            "用哪些账号：'all'=账号库里全部；'random:3'=随机挑 3 个；"
                            "也可以用账号 id 或昵称，逗号分隔（例如 'acc-demo-0001,示例账号'）。"
                            "默认 all"
                        ),
                    },
                    "count": {
                        "type": "integer",
                        "description": "每个账号处理目标用户的几条作品，默认 5。说“最新作品”就用 1",
                    },
                    "targets": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "**一次操作多个目标**时用这个（比如「用同一个账号给这两个号的作品点赞」）："
                            "把每个目标（抖音号 / 主页链接 / 短链）放一个元素。"
                            "也可以用 target 传一串、用逗号分隔。"
                        ),
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["sequential", "parallel"],
                        "description": (
                            "多账号怎么跑：sequential=一个账号跑完再跑下一个（默认，更稳）；"
                            "parallel=同时打开多个浏览器窗口一起跑（更快）。"
                            "用户说“同时 / 一起 / 并行 / 多开 / 同时进行”时用 parallel"
                        ),
                    },
                    "max_parallel": {
                        "type": "integer",
                        "description": "mode=parallel 时最多同时开几个浏览器窗口，默认 3",
                    },
                    "dry_run": {
                        "type": "boolean",
                        "description": "true=只检测不操作（试运行）。用户明确说“试运行/先看看”时才用 true",
                    },
                    "force": {
                        "type": "boolean",
                        "description": (
                            "true=强制重做：忽略“这条作品本地已经做过”的记录，重新点赞/收藏/评论。"
                            "用户说“再评论一次 / 再做一遍 / 重新操作这条 / 强制重做”时用它"
                        ),
                    },
                    "order": {
                        "type": "string",
                        "enum": ["account", "target"],
                        "description": (
                            "多账号 × 多目标时的顺序：account=一个账号先把所有目标跑完，再换下一个账号（默认）；"
                            "target=所有账号先把第一个目标跑完，再一起跑下一个目标"
                        ),
                    },
                    "kind": {
                        "type": "string",
                        "enum": ["task", "new_works"],
                        "description": (
                            "★ v1.0.9：task=普通任务（默认，处理每个目标的前 count 条作品）；"
                            "new_works=**只盯新作品（最近 N 小时）**（循环监测）："
                            "用推荐方式进目标主页 → 从列表最上面点开作品 → 读**作品页左下角作者行的时间**"
                            "（`@昵称 · 14小时前`）→ **够新（年龄 <= actions.new_works_max_age_hours，"
                            "默认 2 小时）而且没做过**就做 推荐+点赞+收藏+评论；太旧就跳过（最多看 "
                            "actions.new_works_scan_count 条，默认 3）；做完回推荐页浏览（=检测间隔），"
                            "时间到再检测，多个目标**轮流盯**，做过的作品不重复做；"
                            "运行分钟数看 actions.new_works_minutes"
                            "（**0 = 不限时，直到用户点「停止运行」**），**与 count 无关**。"
                            "用户说「只盯新作品 / 只看 3 小时内发的 / 今天发了新作品就三连 / 新作品循环监测」时用它"
                        ),
                    },
                },
                "required": ["target", "actions"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "task_status",
            "description": "查看当前任务状态：是否在跑、跑到第几个账号、最近结果。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "stop_task",
            "description": (
                "停止任务：不填 account = **强制停止全部**（立刻关浏览器、杀本项目 profile 的 Chrome，1~3 秒内停）；"
                "填 account = **只停某一个账号**的任务，其它账号继续跑（并行模式用）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "account": {
                        "type": "string",
                        "description": "只停这个账号（id / 昵称 / 序号）；不填 = 停全部（强制停止）",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "auto_all",
            "description": (
                "**🚀 一键全自动**（和控制台那个按钮完全一样）：账号库里**所有账号** × 目标库里**所有目标**，"
                "每个目标处理最新 count 条作品，每条做 点赞+收藏+评论；"
                "做完一个目标会回大厅推荐页浏览一会儿（按 actions.gap_* 的间隔）。"
                "并行还是依次由 mode 决定。count 不填就用 config.yaml 里的 actions.auto_all_count（默认 3）。"
                "用户说「一键全自动 / 全部账号把全部目标都跑一遍 / 所有号都上，每个目标做 3 条」时用它。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "count": {"type": "integer", "description": "每个目标处理几条作品（1~20，默认读 actions.auto_all_count）"},
                    "mode": {
                        "type": "string",
                        "enum": ["sequential", "parallel"],
                        "description": "sequential=一个号一个号来（默认，更稳）；parallel=并行多窗口（更快）",
                    },
                    "max_parallel": {"type": "integer", "description": "并行时最多同时开几个窗口，默认 3"},
                    "dry_run": {"type": "boolean", "description": "true=只检测不操作，默认 false"},
                    "actions": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["like", "collect", "comment"]},
                        "description": "要做的动作，默认 [like, collect, comment]",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "monitor",
            "description": (
                "★ 养号 + 新作品监测：让一个操作号盯住一个目标账号，"
                "浏览它的作品（每条停留若干分钟）→ 回大厅浏览若干分钟 → 每隔若干分钟检查一次"
                "「目标有没有发新作品」；没有就继续养号，有就对**最新那一条**点赞收藏评论，然后接着循环。"
                "用户说「让某某盯着 xxx 这个号 / 有新品就三连 / 养号监测 / 一直跑着看它更新」时用这个工具。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["start", "stop", "status", "config"],
                        "description": "start=开始监测；stop=停止；status=看现在跑到哪了；config=只改设置不启动",
                    },
                    "account": {"type": "string", "description": "操作号：昵称 / id / 序号（第2个）/ random:1"},
                    "target": {"type": "string", "description": "目标账号：抖音号 / 主页链接 / 昵称 / 目标库序号"},
                    "browse_minutes": {"type": "number", "description": "浏览目标作品每条停留几分钟（默认 3）"},
                    "browse_max_minutes": {"type": "number", "description": "同上上限（不填就等于 browse_minutes）"},
                    "lobby_minutes": {"type": "number", "description": "回大厅浏览几分钟（默认 2）"},
                    "lobby_max_minutes": {"type": "number", "description": "同上上限（不填就等于 lobby_minutes）"},
                    "browse_limit": {
                        "type": "number",
                        "description": "★ 每轮最多浏览几条作品（默认 5，只看最新/最上面那几条；0 = 不限，把主页扫到的全看完）",
                    },
                    "check_interval_minutes": {"type": "number", "description": "每隔几分钟检查一次新作品（默认 30）"},
                    "stop_mode": {
                        "type": "string",
                        "enum": ["manual", "timed"],
                        "description": "manual=一直跑到手动停止（默认）；timed=到 duration_minutes 自动停",
                    },
                    "duration_minutes": {"type": "number", "description": "stop_mode=timed 时跑多少分钟"},
                    "actions": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "发现新作品时做哪些动作，默认 [like, collect, comment]",
                    },
                },
                "required": ["action"],
            },
        },
    },
    # ------------------------------------------------------------
    #  ★ v1.0.24：**登录账号系统**（打开软件的人，不是抖音操作号！）
    #  权限：user_list / user_add / user_delete 只有「开发程序员」能用；
    #        user_update / user_set_password / user_set_avatar / user_set_nickname
    #        / user_login_history 默认只能作用于**自己**（developer 例外）。
    # ------------------------------------------------------------
    {
        "type": "function",
        "function": {
            "name": "user_whoami",
            "description": "看**当前登录这个软件的人**是谁（账号 / 昵称 / 等级）。用户问「我现在是谁 / 我是什么等级」时用它。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "user_list",
            "description": (
                "**列出所有登录账号**（含解密后的明文密码、等级、最近登录、登录次数）。"
                "★ 只有开发程序员（developer）能用。用户说「列出所有账号 / 都有哪些账号」时用它。"
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "user_add",
            "description": (
                "**新增一个登录账号**（账号/密码/昵称/等级）。★ 只有开发程序员能用；"
                "账号是主键，不能和已有的重复。用户说「加一个账号 555 / 新增组员账号」时用它。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "account": {"type": "string", "description": "账号（主键，不能重复）"},
                    "password": {"type": "string", "description": "密码（不填默认 123456）"},
                    "nickname": {"type": "string", "description": "昵称（不填就用账号）"},
                    "level": {
                        "type": "string",
                        "enum": ["developer", "boss", "leader", "member"],
                        "description": "等级：developer=开发程序员 / boss=老板 / leader=组长 / member=组员（默认）",
                    },
                },
                "required": ["account", "password"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "user_update",
            "description": (
                "**改账号信息**（昵称 / 等级）。开发程序员可以改任何账号；普通账号**只能改自己的昵称**"
                "（改等级/改别人 → 权限不足）。账号本身（主键）不可改。"
                "用户说「把 111 的昵称改成 老板张」时用它。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "account": {"type": "string", "description": "要改哪个账号（不填 = 自己）"},
                    "nickname": {"type": "string", "description": "新昵称（不改就不填）"},
                    "level": {"type": "string", "enum": ["developer", "boss", "leader", "member"],
                              "description": "新等级（只有开发程序员能改）"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "user_delete",
            "description": (
                "**删除一个登录账号**。★ 只有开发程序员能用，**且不能删自己**；"
                "用户说「删除账号 444」时用它（删前先确认是哪个账号）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {"account": {"type": "string", "description": "要删掉的账号"}},
                "required": ["account"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "user_set_password",
            "description": (
                "**改密码**。改自己必须提供 old_password（旧密码）；开发程序员改别人不需要旧密码。"
                "用户说「改我的密码为 xxx」/「把 222 的密码改成 abc123」时用它。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "account": {"type": "string", "description": "改谁的密码（不填 = 自己）"},
                    "new_password": {"type": "string", "description": "新密码"},
                    "old_password": {"type": "string", "description": "旧密码（改自己时必填）"},
                },
                "required": ["new_password"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "user_set_nickname",
            "description": "**改自己的昵称**（每个人的权限）。用户说「把我的昵称改成 小张」时用它。",
            "parameters": {
                "type": "object",
                "properties": {"nickname": {"type": "string", "description": "新昵称"}},
                "required": ["nickname"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "user_set_avatar",
            "description": (
                "**换自己的头像**：给一个本机图片路径（png/jpg），程序会复制到 "
                "data/users_avatars/<账号>.<扩展名> 并记进配置。"
            ),
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "本机图片的完整路径"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "user_login_history",
            "description": (
                "**看登录记录**。在线时从服务器拉（含设备/主机/IP/最近心跳/在线状态）；"
                "离线（连不上服务器）时明确拒绝。默认看自己的；开发程序员可以传 account 看别人的。"
            ),
            "parameters": {
                "type": "object",
                "properties": {"account": {"type": "string", "description": "看谁的（不填 = 自己）"}},
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "user_kick",
            "description": (
                "★v1.0.27 **强制下线**（只有开发程序员）：让该账号在**所有电脑**上的登录立刻失效——"
                "那些电脑的心跳会收到 401，然后自动停止任务并弹登录窗。需要联网。"
            ),
            "parameters": {
                "type": "object",
                "properties": {"account": {"type": "string", "description": "要踢下线的账号"}},
                "required": ["account"],
            },
        },
    },
]

_FOLLOWING_WORDS = ("following", "关注流", "关注列表", "关注的人", "第一个关注", "关注的第一个人")


def _minutes_or_seconds(value: Any, force_unit: str = "") -> float:
    """★ v1.5.7：把"验证码等我 3 分钟 / 等我 90 秒 / 2 分半"这类说法换成**秒数**。

    认这些写法：
        · 纯数字        → 按 `force_unit`（默认秒）算（"120" → 120 秒）；
        · "3 分钟" / "3min" / "3m" / "3分" → 180 秒；
        · "90 秒" / "90s"   → 90 秒；
        · "2 分半" / "2.5 分钟" → 150 秒；
        · 0 / "0" / "不等" / "关" → 0（= 不等待，立即关页面 + 中止该账号）。
    解析不出来就按默认 120 秒（别把设置写成 0 把用户的功能关掉）。
    """
    if isinstance(value, bool):
        return 120.0 if value else 0.0
    if isinstance(value, (int, float)):
        return float(value) * 60.0 if force_unit == "minute" else float(value)
    text = str(value or "").strip().lower().replace(" ", "")
    if not text:
        return 120.0
    if any(k in text for k in ("不等", "不要等", "别等", "不等待", "不用等", "关掉", "关闭验证码等待")) or text in (
        "关", "off", "none", "no", "false", "立即", "立刻", "0秒", "0s",
    ):
        return 0.0
    half = "半" in text
    text = text.replace("半", "")
    import re as _re

    m = _re.search(r"(\d+(?:\.\d+)?)", text)
    if not m:
        return 120.0
    num = float(m.group(1))
    # ★ 注意：只认「分/分钟/min/分钟数」，**不能**用裸 "m"（"120" 里没有 m，但 "min" 有；
    #   裸 m 会把 "1m" 之外的东西也误判成分钟，宁可保守）
    is_minute = force_unit == "minute" or any(u in text for u in ("分", "min", "钟"))
    secs = num * 60.0 if is_minute else num
    if half:
        secs += 30.0
    return float(secs)


def resolve_target(target: str, count: int | None = None, targets_store=None) -> dict:
    """把用户/大模型给的目标字符串翻译成 runner 认识的 {source, query}。

    target 支持：抖音号 / 昵称 / 主页链接 / 短链 / 作品链接 /
                 following（关注流）/ first_work / home /
                 **序号**（"第3个"、"3号"、"序号3"、"#3" → 取目标库里的第 3 个）
    """
    t = (target or "").strip()
    low = t.lower()
    if low in ("feed", "关注流当前作品"):
        return {"source": "feed", "query": ""}
    if low in ("first_work", "firstwork", "第一个作品", "关注的第一个作品", "关注的第一个视频", "第一个视频"):
        return {"source": "work", "query": ""}
    if low in ("home", "首页", "推荐", "首页推荐流", "推荐流"):
        return {"source": "home", "query": ""}
    if any(w in t for w in _FOLLOWING_WORDS) or low in ("follow", "following"):
        return {"source": "profile", "query": ""}
    if not t:
        return {"source": "search", "query": ""}
    # ★ 序号：按目标库里的顺序取第 N 个（list_targets 显示的序号就是这个顺序）
    if targets_store is not None:
        m = re.fullmatch(r"(?:#|no\.?|第)?\s*(\d+)\s*(?:个|号|条)?", low)
        if m:
            items = targets_store.list()
            idx = int(m.group(1))
            if 1 <= idx <= len(items):
                it = items[idx - 1]
                return {"source": "search", "query": (it.url or it.douyin_id or it.display_name())}
            # 序号超范围（或本来就是个纯数字抖音号）→ 按普通抖音号处理
    # 主页链接 / sec_uid / 抖音号 / 昵称 都交给 search 模式（feed.py 里会自己判断）
    return {"source": "search", "query": t}


def expand_target_set(selector: Any, targets_store) -> list[str]:
    """把"目标集合描述"展开成一串目标（给任务预设用）。

    支持：all / random:N / 序号列表（1,3,5 / 第2个）/ 昵称或抖音号 / 链接。
    """
    if targets_store is None:
        return []
    items = targets_store.list()
    if not items:
        return []
    if isinstance(selector, (list, tuple)):
        wanted = [str(x).strip() for x in selector if str(x).strip()]
    else:
        wanted = [x.strip() for x in re.split(r"[,，、;；\s]+", str(selector or "all")) if x.strip()]
    if not wanted or wanted[0].lower() in ("all", "全部", "所有", "*"):
        return [t.url or t.douyin_id or t.display_name() for t in items]

    out: list[str] = []
    for token in wanted:
        m = re.fullmatch(r"(?:random|随机)[:：]?(\d*)", token, re.I)
        if m:
            n = int(m.group(1)) if m.group(1) else 1
            n = max(1, min(n, len(items)))
            pool = [t for t in items if (t.url or t.douyin_id) not in out]
            for t in random.sample(pool, min(n, len(pool))):
                out.append(t.url or t.douyin_id or t.display_name())
            continue
        m = re.fullmatch(r"(?:#|no\.?|第)?\s*(\d+)\s*(?:个|号|条)?", token, re.I)
        if m:
            idx = int(m.group(1))
            if 1 <= idx <= len(items):
                t = items[idx - 1]
                v = t.url or t.douyin_id or t.display_name()
                if v not in out:
                    out.append(v)
            continue
        hit = next((t for t in items if t.id == token or t.nickname == token or t.douyin_id == token), None)
        if hit is not None:
            v = hit.url or hit.douyin_id or hit.display_name()
            if v not in out:
                out.append(v)
        elif token:
            out.append(token)      # 也允许直接写抖音号/链接（不在库里也能跑）
    return out or [t.url or t.douyin_id or t.display_name() for t in items]


def pick_accounts(selector: Any, store, logger=None) -> list:
    """按 'all' / 'random:N' / id或昵称 / **序号**（第2个、2号、序号2、#2）挑账号。"""
    accounts = store.list()
    if not accounts:
        return []
    if isinstance(selector, (list, tuple)):
        wanted = [str(x).strip() for x in selector if str(x).strip()]
    else:
        wanted = [x.strip() for x in re.split(r"[,，、\s]+", str(selector or "all")) if x.strip()]

    if not wanted or wanted[0].lower() in ("all", "全部", "所有", "*"):
        return accounts

    picked: list = []
    for token in wanted:
        m = re.fullmatch(r"(?:random|随机)[:：]?(\d*)", token, re.I)
        if m:
            n = int(m.group(1)) if m.group(1) else 1
            n = max(1, min(n, len(accounts)))
            pool = [a for a in accounts if a not in picked]
            picked.extend(random.sample(pool, min(n, len(pool))))
            continue
        # ★ 序号：第2个 / 2号 / 序号2 / #2 → 按账号库当前顺序取
        m = re.fullmatch(r"(?:#|no\.?|第|序号)?\s*(\d+)\s*(?:个|号|条)?", token, re.I)
        if m:
            idx = int(m.group(1))
            if 1 <= idx <= len(accounts) and accounts[idx - 1] not in picked:
                picked.append(accounts[idx - 1])
            continue
        hit = next((a for a in accounts if a.id == token or a.nickname == token), None)
        if hit is not None and hit not in picked:
            picked.append(hit)
    return picked or accounts


class TaskTools:
    """工具的实际执行者。"""

    def __init__(self, cfg, logger, store, manager, targets=None, questions=None, presets=None, monitor=None):
        self.cfg = cfg
        self.log = logger
        self.store = store
        self.manager = manager
        self.targets = targets  # 目标账号库（可能为 None）
        self.questions = questions  # 常用问题库（可能为 None）
        self._presets = presets  # 任务预设库（可能为 None，用的时候再建）
        self._schedules = None   # 定时计划库（可能为 None，用的时候再建）
        self.monitor = monitor   # ★ v1.4.6 养号监测管理器（可能为 None，用的时候再建）

    # ---------- 任务预设（配方）----------
    def _preset_store(self):
        if getattr(self, "_presets", None) is None:
            from ..presets_store import PresetStore

            self._presets = PresetStore(self.cfg, self.log)
        return self._presets

    def presets(
        self,
        action: str = "list",
        name: str = "",
        accounts: str = "all",
        targets: str = "all",
        actions: list | None = None,
        count: int = 1,
        mode: str = "sequential",
        max_parallel: int = 3,
        browse: bool = False,
        stay_seconds: int = 30,
    ) -> dict:
        """任务预设：看 / 存 / 跑 / 删。"""
        from ..presets_store import ACTIONS, Preset

        st = self._preset_store()
        act = (action or "list").strip().lower()

        if act in ("list", "ls", "查看", "列表"):
            items = st.list()
            if not items:
                return {
                    "ok": True,
                    "count": 0,
                    "message": "还没有任何预设。可以这样存一条：「把所有操作号对目标库全部目标的最新作品点赞收藏评论」存成预设 日常三连。",
                }
            return {
                "ok": True,
                "count": len(items),
                "presets": [{"序号": i, **p.to_dict()} for i, p in enumerate(items, 1)],
                "message": "现有预设：\n" + "\n".join(f"{i}. {p.summary()}" for i, p in enumerate(items, 1)),
            }

        if act in ("save", "add", "保存", "新建"):
            p = Preset(
                name=(name or "").strip(),
                accounts=str(accounts or "all"),
                targets=str(targets or "all"),
                actions=[a for a in (actions or []) if a in ACTIONS],
                count=max(1, int(count or 1)),
                mode=("parallel" if str(mode or "").lower().startswith("par") else "sequential"),
                max_parallel=max(1, int(max_parallel or 3)),
                browse=bool(browse),
                stay_seconds=max(1, int(stay_seconds or 30)),
            )
            ok, msg = st.save(p)
            return {"ok": ok, "message": msg, "preset": p.to_dict()}

        if act in ("run", "执行", "跑", "运行"):
            ok, msg = st.run(name, self.manager, self.store, self.targets, self.log)
            return {"ok": ok, "message": msg}

        if act in ("delete", "del", "删除"):
            ok, msg = st.delete(name)
            return {"ok": ok, "message": msg}

        return {"ok": False, "error": f"不认识的操作：{action}（可用 list / save / run / delete）"}

    # ---------- 定时运行 / 开机自启 ----------
    def _schedule_store(self):
        if getattr(self, "_schedules", None) is None:
            from ..scheduler import ScheduleStore

            self._schedules = ScheduleStore(self.cfg, self.log)
        return self._schedules

    def schedule(
        self,
        action: str = "list",
        name: str = "",
        preset: str = "",
        start: str = "",
        stop: str = "",
        days: Any = None,
        enabled: bool = True,
        autostart_on_boot: bool = False,
    ) -> dict:
        """定时计划：list / save / delete / enable / disable / run_now / log。"""
        from .. import scheduler as sch

        st = self._schedule_store()
        act = (action or "list").strip().lower()

        if act in ("list", "ls", "查看", "列表"):
            items = st.list()
            due = st.due_now()
            if not items:
                return {
                    "ok": True,
                    "count": 0,
                    "message": (
                        "现在还没有定时计划。可以这样说：「明天早上九点自动启动项目，用预设XXX；下午六点自动关闭」，"
                        "我就存一条计划（同时注册 Windows 任务计划，关掉软件也会到点自动跑）。"
                    ),
                }
            return {
                "ok": True,
                "count": len(items),
                "schedules": [{"序号": i, **s.to_dict(), "今天跑过": st.ran_today(s.name)} for i, s in enumerate(items, 1)],
                "due_now": [d["reason"] for d in due],
                "message": "现有定时计划：\n" + "\n".join(f"{i}. {s.summary()}" for i, s in enumerate(items, 1)),
            }

        if act in ("save", "add", "保存", "新建", "设置"):
            nm = (name or "").strip()
            if not nm:
                return {"ok": False, "error": "计划得有个名字，例如「早上九点日常」"}
            pre = (preset or "").strip()
            if not pre:
                return {"ok": False, "error": "要指定跑哪个预设（preset）；用户没提就先问，或用 presets action=list 看看有哪些"}
            if not self._preset_store().get(pre):
                return {
                    "ok": False,
                    "error": f"预设「{pre}」不存在；先用 presets 工具看看有哪些预设，或先存一条预设",
                }
            st_time = sch.parse_hm(start, "")
            if not st_time:
                return {"ok": False, "error": f"开始时间「{start}」看不懂，要写成 09:00 这样"}
            sp_time = sch.parse_hm(stop, "") if str(stop or "").strip() else ""
            if str(stop or "").strip() and not sp_time:
                return {"ok": False, "error": f"结束时间「{stop}」看不懂，要写成 18:00 这样（或者不填）"}
            sched = sch.Schedule(
                name=nm, preset=pre, start=st_time, stop=sp_time, days=sch.norm_days(days),
                enabled=bool(enabled), autostart_on_boot=bool(autostart_on_boot),
            )
            old = st.get(nm)
            if old is not None:
                sched.created_at = old.created_at or sched.created_at
            ok, msg = st.save(sched)
            if not ok:
                return {"ok": False, "error": msg}
            sync_msgs = sch.sync_all(st, self.log)
            return {
                "ok": True,
                "message": msg + "\nWindows 任务计划：" + "；".join(sync_msgs),
                "schedule": sched.to_dict(),
                "task": sch.task_name(nm),
                "sync": sync_msgs,
                "note": "到点会自动把程序拉起来跑这个预设（哪怕软件是关着的）；结束时间到了会自动停止。",
            }

        if act in ("delete", "del", "删除", "取消"):
            s = st.get(name)
            if s is None:
                return {"ok": False, "error": f"没有这个计划：{name}"}
            ok, msg = st.delete(name)
            if not ok:
                return {"ok": False, "error": msg}
            sch.unregister_start(s.name, self.log)
            sync_msgs = sch.sync_all(st, self.log)
            return {"ok": True, "message": msg + "\n" + "；".join(sync_msgs), "sync": sync_msgs}

        if act in ("enable", "启用", "disable", "停用"):
            want = act in ("enable", "启用")
            ok, msg = st.set_enabled(name, want)
            if not ok:
                return {"ok": False, "error": msg}
            sync_msgs = sch.sync_all(st, self.log)
            return {"ok": True, "message": msg + "\n" + "；".join(sync_msgs), "sync": sync_msgs}

        if act in ("run_now", "run", "立刻跑", "立即运行"):
            if self.manager.state.running:
                return {"ok": False, "error": "现在已经有任务在跑了，等它结束再让计划跑"}
            ok, msg = sch.run_schedule(name, cfg=self.cfg, logger=self.log, wait=False)
            return {"ok": ok, "message": msg}

        if act in ("log", "logs", "记录", "日志"):
            recs = sch.read_log(20)
            if not recs:
                return {"ok": True, "count": 0, "message": "还没有执行记录（data/schedule_log.jsonl 是空的）"}
            lines = [
                f"{'✔' if r.get('ok') else '✘'} [{r.get('ts')}] {r.get('action')} {r.get('schedule') or ''} {r.get('reason') or ''}"
                for r in recs
            ]
            return {"ok": True, "count": len(recs), "records": recs, "message": "最近执行记录：\n" + "\n".join(lines)}

        return {"ok": False, "error": f"不认识的操作：{action}（可用 list / save / delete / enable / disable / run_now / log）"}

    # ---------- 常用问题（对话框下面那些小按钮）----------
    def list_questions(self) -> dict:
        if self.questions is None:
            return {"ok": False, "error": "常用问题库没初始化"}
        items = self.questions.list()
        return {
            "ok": True,
            "count": len(items),
            "questions": [{"序号": i + 1, "内容": t} for i, t in enumerate(items)],
            "hint": "这些就是对话框下方的常用问题按钮。可以 add_question / update_question / delete_question 改。",
        }

    def add_question(self, text: str, index: int | None = None) -> dict:
        if self.questions is None:
            return {"ok": False, "error": "常用问题库没初始化"}
        ok, msg = self.questions.add(text, index)
        return {"ok": ok, "message": msg, "questions": self.questions.list()}

    def delete_question(self, which: str) -> dict:
        if self.questions is None:
            return {"ok": False, "error": "常用问题库没初始化"}
        ok, msg = self.questions.delete(which)
        return {"ok": ok, "message": msg, "questions": self.questions.list()}

    def update_question(self, which: str, text: str) -> dict:
        if self.questions is None:
            return {"ok": False, "error": "常用问题库没初始化"}
        ok, msg = self.questions.update(which, text)
        return {"ok": ok, "message": msg, "questions": self.questions.list()}

    # ---------- 目标账号库 ----------
    def list_targets(self) -> dict:
        if self.targets is None:
            return {"ok": False, "error": "目标账号库没初始化"}
        items = self.targets.list()
        return {
            "ok": True,
            "count": len(items),
            "pinned_count": sum(1 for t in items if getattr(t, "pinned", False)),
            "targets": [
                {
                    "序号": i,
                    "id": t.id,
                    "nickname": t.display_name(),
                    "douyin_id": t.douyin_id,
                    "url": t.url,
                    "sec_uid": t.sec_uid,
                    "runs": t.runs,
                    "has_avatar": bool(t.avatar),
                    # ★ v1.5.5（任务 21）：回显置顶状态（置顶的排在最前面，跑任务时优先）
                    "pinned": bool(getattr(t, "pinned", False)),
                    "pinned_at": str(getattr(t, "pinned_at", "") or ""),
                }
                for i, t in enumerate(items, 1)
            ],
            "hint": (
                "这些是「要操作谁的作品」的目标账号，**置顶的排在最前面**（跑任务时优先操作它们）。"
                "run_task / browse 的 target 可以写：**序号**（'第2个'、'3号'）、昵称、抖音号或链接；"
                "写 'all' 或 '1,3,5' 也可以一次多个目标。"
                "用户说「把 xx 置顶 / 取消置顶」→ 用 pin_target。"
            ),
        }

    def pin_target(self, target: Any, pinned: bool = True) -> dict:
        """★ v1.5.5（任务 21）：把目标库里的目标**置顶 / 取消置顶**（支持多选、按序号、all）。

        置顶的目标会排到目标库最前面，控制台显示 📌，跑任务（run_task / auto_all / 预设）
        时**优先**操作它。target 的写法和 delete_target 一样：
        昵称 / 抖音号 / 主页链接 / id / 序号（第2个、3号、#3）/ 多个用逗号隔开 / all。
        """
        if self.targets is None:
            return {"ok": False, "error": "目标账号库没初始化"}
        raw = str(target or "").strip()
        want = bool(pinned)
        items = self.targets.list()
        if not items:
            return {"ok": False, "error": "目标账号库是空的，先 add_target 加一个"}

        def _by_index(token: str):
            m = re.fullmatch(r"(?:#|no\.?|第)?\s*(\d+)\s*(?:个|号|条)?", token.strip(), re.I)
            if not m:
                return None
            idx = int(m.group(1))
            return items[idx - 1] if 1 <= idx <= len(items) else None

        if raw.lower() in ("all", "全部", "所有", "*"):
            picked = list(items)
        else:
            tokens = [t for t in re.split(r"[,，、;；\s]+", raw) if t]
            if not tokens:
                return {"ok": False, "error": "要置顶哪个目标？给我昵称 / 抖音号 / 链接 / 序号（也可以 all）"}
            picked, missing = [], []
            for token in tokens:
                hit = _by_index(token) or self.targets.get(token)
                if hit is None:
                    missing.append(token)
                elif hit.id not in [p.id for p in picked]:
                    picked.append(hit)
            if not picked:
                return {"ok": False, "error": f"目标库里没有：{'、'.join(missing)}"}

        done, failed = [], []
        for t in picked:
            try:
                if self.targets.set_pinned(t.id, want):
                    done.append(t.display_name())
                else:
                    failed.append(t.display_name())
            except Exception as exc:  # noqa: BLE001
                failed.append(f"{t.display_name()}（{exc}）")
        if not done:
            return {"ok": False, "error": f"没能置顶：{'、'.join(failed) or '未知原因'}"}
        order = "、".join(t.display_name() for t in self.targets.list()[:5])
        if want:
            msg = (
                f"已把 {len(done)} 个目标**置顶**：{'、'.join(done)}。"
                f"它们现在排在目标库最前面（当前顺序：{order}…），跑任务时会**优先**操作它们。"
            )
        else:
            msg = f"已取消 {len(done)} 个目标的置顶：{'、'.join(done)}。"
        return {"ok": True, "pinned": bool(want), "targets": done, "failed": failed,
                "order": [t.display_name() for t in self.targets.list()], "message": msg}

    def add_target(self, query: Any, quick: bool = False) -> dict:
        """把目标账号加进目标账号库。

        query 可以是一个，也可以是逗号分隔的一串（#5：一次说好几个就一次加完，不用逐条确认）。
        quick=True → 不打开浏览器，直接把抖音号记下来（#2：嫌抓头像麻烦时用）。
        """
        if self.targets is None:
            return {"ok": False, "error": "目标账号库没初始化"}
        items = [x.strip() for x in re.split(r"[,，、;；\n]+", str(query or "")) if x.strip()]
        if not items:
            return {"ok": False, "error": "给我一个抖音号或主页链接"}
        if len(items) > 1:
            results = []
            for one in items:
                r = self.add_target(one, quick=quick)
                results.append(f"{one}: {'已加入' if r.get('ok') else r.get('error')}")
                if self.manager.state.running:      # 抓头像的会开浏览器，得等上一个跑完
                    import time as _t
                    for _ in range(60):
                        _t.sleep(2)
                        if not self.manager.state.running:
                            break
            return {"ok": True, "message": "已批量处理 " + str(len(items)) + " 个目标：" + "；".join(results)}
        q = items[0]
        if quick:
            t = self.targets.add(nickname=q, url="", douyin_id=q)
            return {"ok": True, "message": f"已把「{q}」记进目标库（只记了抖音号，没抓头像）", "target": t.to_dict()}
        if self.manager.state.running:
            return {"ok": False, "error": "现在有任务在跑，等它结束再添加目标"}
        existing = self.targets.get(q)
        if existing is not None:
            return {"ok": True, "message": f"目标账号库里已经有「{existing.display_name()}」了，不用重复添加", "target": existing.to_dict()}
        acc = self.store.default()
        if acc is None:
            return {"ok": False, "error": "账号库里没有账号，先登录一个"}
        ok, msg = self.manager.start(
            account_id=acc.id, actions=["like"], max_videos=1, source="search",
            dry_run=True, mode="add_target", target_query=q,
        )
        if not ok:
            return {"ok": False, "error": msg}
        return {"ok": True, "message": f"正在搜索并保存目标「{q}」，十几秒后目标库里会出现（我会告诉你）"}

    def delete_target(self, key: str) -> dict:
        """从目标库删除（★ v1.5.3：支持**多选/批量**和**按序号**）。

        key 可以是：
            · 单个：昵称 / 抖音号 / 主页链接 / id；
            · 序号：'第2个'、'3号'、'#3'（list_targets 里的序号）；
            · 多个：用逗号/顿号/空格分隔，例如 '1,3,5' 或 '张三、李四'；
            · 'all' / '全部' → 清空目标库。
        """
        if self.targets is None:
            return {"ok": False, "error": "目标账号库没初始化"}
        raw = str(key or "").strip()
        if not raw:
            return {"ok": False, "error": "要删哪个目标？给我昵称 / 抖音号 / 链接 / 序号（也可以一次给多个，或直接说 all）"}
        items = self.targets.list()

        def _by_index(token: str):
            m = re.fullmatch(r"(?:#|no\.?|第)?\s*(\d+)\s*(?:个|号|条)?", token.strip(), re.I)
            if not m:
                return None
            idx = int(m.group(1))
            if 1 <= idx <= len(items):
                return items[idx - 1]
            return None

        if raw.lower() in ("all", "全部", "所有", "*", "清空"):
            picked = list(items)
            if not picked:
                return {"ok": True, "deleted": 0, "message": "目标库本来就是空的", "remaining": []}
        else:
            tokens = [t for t in re.split(r"[,，、;；\s]+", raw) if t]
            picked = []
            missing = []
            for token in tokens:
                hit = _by_index(token) or self.targets.get(token)
                if hit is None:
                    missing.append(token)
                    continue
                if hit.id not in [p.id for p in picked]:
                    picked.append(hit)
            if not picked:
                names = "、".join(f"{i}.{t.display_name()}" for i, t in enumerate(items, 1)) or "（目标库是空的）"
                return {"ok": False, "error": f"目标库里没有「{raw}」。现有目标：{names}"}
            if missing:
                self.log.debug("delete_target：这些没找到，已跳过 %s", missing)

        done, failed = [], []
        for t in picked:
            try:
                ok, msg = self.targets.delete(t.id)
            except Exception as exc:  # noqa: BLE001
                ok, msg = False, str(exc)
            (done if ok else failed).append(t.display_name() if ok else f"{t.display_name()}（{msg}）")
        remaining = [t.display_name() for t in self.targets.list()]
        return {
            "ok": bool(done),
            "deleted": len(done),
            "deleted_names": done,
            "failed": failed,
            "remaining": remaining,
            "message": (
                f"已从目标库删除 {len(done)} 个目标：{'、'.join(done)}"
                + (f"；{len(failed)} 个没删掉：{'、'.join(failed)}" if failed else "")
                + f"。目标库还剩 {len(remaining)} 个。"
            ),
        }

    def rename_account(self, account: str = "", nickname: str = "") -> dict:
        """★ v1.5.3：给账号库里的账号**改名**（只改显示昵称，不动登录态）。

        用户说「把梅子好物改名叫 梅子 / 这个号名字写错了改一下」时用它。
        """
        name = (nickname or "").strip()
        if not name:
            return {"ok": False, "error": "要改成什么名字？给我一个新昵称"}
        token = (account or "").strip()
        if not token:
            return {"ok": False, "error": "给哪个账号改名？给我账号 id / 昵称 / 序号"}
        picked = pick_accounts(token, self.store, self.log)
        if not picked:
            return {"ok": False, "error": f"账号库里没有「{token}」"}
        hit = picked[0]
        old = hit.display_name()
        try:
            ok, msg = self.store.rename(hit.id, name)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"改名失败：{exc}"}
        if not ok:
            return {"ok": False, "error": msg}
        return {
            "ok": True,
            "account": {"id": hit.id, "old": old, "new": name},
            "message": f"已把账号「{old}」改名为「{name}」（登录态、处理记录都不受影响）",
            "remaining": [a.display_name() for a in self.store.list()],
        }

    # ---------- 工具 1：列账号 ----------
    def list_accounts(self) -> dict:
        accounts = self.store.list()
        return {
            "ok": True,
            "count": len(accounts),
            "accounts": [
                {
                    "序号": i,
                    "id": a.id,
                    "nickname": a.display_name(),
                    "has_login": a.profile_dir.exists(),
                    "runs": a.runs,
                    "last_used_at": a.last_used_at,
                    "last_result": a.last_result,
                    "search_blocked": a.is_search_blocked(),
                    "login_expired": a.is_login_expired(),
                    "need_captcha": a.is_need_captcha(),
                    # ★ v1.0.15：点赞/收藏受限（带它的号跑任务时跳过点赞与收藏，评论照常）
                    "like_blocked": a.is_like_blocked(),
                    "flags": sorted((a.flags or {}).keys()),
                }
                for i, a in enumerate(accounts, 1)
            ],
            "hint": (
                "用哪一个 / 哪几个账号，可以把**序号**（如 '第2个'、'1,3'）、id 或昵称填进 run_task 的 accounts；"
                "'random:N' = 随机 N 个；'all' = 全部。序号就是上面列表里的「序号」。"
                "★ search_blocked=true 的账号被标记了「搜索不可用（502）」："
                "需要搜索抖音号的任务会跳过它（关注流/个人主页不受影响）；"
                "要解除就让用户说「解除 xxx 的搜索限制」，用 account_flag(action=clear)。"
                "★ login_expired=true 的账号登录态已失效（跑任务时发现没登录）："
                "让用户说「重新登录 xxx」，用 login_account(account=...) 打开二维码刷新登录态。"
                "★ like_blocked=true 的账号被标记了「⚠ 点赞收藏受限」（点赞/收藏连续失败，"
                "或页面弹出「操作频繁/点赞失败」这类提示）：跑任务时会**跳过点赞与收藏**，"
                "**评论照常**；某次点赞/收藏成功会自动清除。"
                "要手动清除就让用户说「清掉 xxx 的点赞限制」，用 account_flag(action=clear, "
                "flag=like_blocked)。"
            ),
        }

    # ---------- 工具 2：添加账号 ----------
    def add_account(self) -> dict:
        if self.manager.state.running:
            return {"ok": False, "error": "现在有任务正在跑，先等它结束（或让它停止）再添加新账号"}
        acc = self.store.create()
        ok, msg = self.manager.start(
            account_id=acc.id,
            actions=["like"],
            max_videos=1,
            source="profile",
            dry_run=False,
            mode="login",
        )
        if not ok:
            try:
                self.store.delete(acc.id)
            except Exception:  # noqa: BLE001
                pass
            return {"ok": False, "error": f"没法开始登录：{msg}"}
        return {
            "ok": True,
            "account_id": acc.id,
            "message": (
                "已经打开了一个 Chrome 窗口（新账号 %s）。请用抖音 App 扫码登录；"
                "登录成功后我会自动把昵称记进账号库，并在这里告诉你。" % acc.id
            ),
            "note": "窗口要是没出现，看一下任务栏里的 Chrome；登录最多等 5 分钟",
        }

    # ---------- 工具 3：删除账号 ----------
    def delete_account(self, account: str) -> dict:
        token = (account or "").strip()
        if not token:
            return {"ok": False, "error": "要删哪个账号？给我账号 id 或者昵称"}
        hit = next((a for a in self.store.list() if a.id == token or a.display_name() == token), None)
        if hit is None:
            names = "、".join(f"{a.display_name()}（{a.id}）" for a in self.store.list()) or "（账号库是空的）"
            return {"ok": False, "error": f"账号库里没有「{token}」。现有账号：{names}"}

        if self.manager.state.running and self.manager.state.account_id == hit.id:
            return {"ok": False, "error": f"「{hit.display_name()}」正在跑任务，先停止再删"}

        name = hit.display_name()
        ok, msg = self.store.delete(hit.id)
        if not ok:
            return {"ok": False, "error": msg + "（如果是浏览器还开着，等几秒或关掉那个 Chrome 窗口再试）"}
        return {
            "ok": True,
            "deleted": {"id": hit.id, "nickname": name},
            "message": f"已删除账号「{name}」（登录态和处理记录一起删掉了）",
            "remaining": [a.display_name() for a in self.store.list()],
        }

    # ---------- 工具 4：重新识别昵称 ----------
    def identify_account(self, account: str = "") -> dict:
        if self.manager.state.running:
            return {"ok": False, "error": "现在有任务在跑，等它结束或先停止再识别昵称"}
        token = (account or "").strip()
        if token:
            hit = next((a for a in self.store.list() if a.id == token or a.display_name() == token), None)
            if hit is None:
                return {"ok": False, "error": f"账号库里没有「{token}」"}
            targets = [hit]
        else:
            targets = [a for a in self.store.list() if not a.nickname] or self.store.list()[:1]
        first = targets[0]
        ok, msg = self.manager.start(
            account_id=first.id, actions=["like"], max_videos=1, source="profile",
            dry_run=True, mode="identify",
        )
        if not ok:
            return {"ok": False, "error": msg}
        return {
            "ok": True,
            "message": f"正在识别「{first.display_name()}」的昵称，大概十几秒；识别好我会告诉你",
            "account": {"id": first.id, "nickname": first.display_name()},
        }

    # ---------- ★ v1.5.4 工具：重新登录（刷新已有账号的登录态）----------
    def login_account(self, account: str = "") -> dict:
        """对账号库里**已有的**账号走一次 mode="login"：打开二维码窗口等扫码。

        用户说「xx 号掉线了 / 重新登录 / 重新扫码 / 刷新登录状态」时调用。
        扫码成功后控制层会清掉该账号的「登录已失效」标记。
        """
        from ..accounts_store import FLAG_LOGIN_EXPIRED

        token = (account or "").strip()
        if not token:
            expired = [a for a in self.store.list() if a.flag(FLAG_LOGIN_EXPIRED)]
            if len(expired) == 1:
                hit = expired[0]
            elif not expired:
                return {
                    "ok": False,
                    "error": "要重新登录哪个账号？给我账号 id / 昵称 / 序号"
                             "（现在没有账号被标记「登录已失效」，所以我不敢替你猜）",
                }
            else:
                names = "、".join(f"{a.display_name()}（{a.id}）" for a in expired)
                return {"ok": False, "error": f"有多个账号登录态失效，请指明哪一个：{names}"}
        else:
            picked = pick_accounts(token, self.store, self.log)
            if not picked:
                return {"ok": False, "error": f"账号库里没有「{token}」"}
            hit = picked[0]

        if self.manager.state.running:
            return {"ok": False, "error": "现在有任务在跑，先等它结束（或点「停止运行」）再重新登录"}
        try:
            ok, msg = self.manager.relogin(hit.id)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"没法开始重新登录：{exc}"}
        if not ok:
            return {"ok": False, "error": msg}
        was_expired = bool(hit.flag(FLAG_LOGIN_EXPIRED))
        return {
            "ok": True,
            "account": {"id": hit.id, "nickname": hit.display_name(), "login_expired": was_expired},
            "message": (
                f"已经打开「{hit.display_name()}」自己的 Chrome 窗口，请用抖音 App 扫码重新登录；"
                "扫码成功后我会自动清掉「登录已失效」标记并告诉你。"
            ),
            "note": "窗口要是没出现在最前面，看一下任务栏里的 Chrome；扫码最多等 5 分钟",
        }

    # ---------- 工具 4.5：账号标记（搜索不可用 / 502、登录已失效、需要验证码）----------
    #: 智能体说的各种叫法 → 真正的标记名
    FLAG_ALIASES = {
        "search_blocked": "search_blocked", "搜索不可用": "search_blocked", "搜索": "search_blocked",
        "502": "search_blocked", "search": "search_blocked",
        "login_expired": "login_expired", "登录已失效": "login_expired", "登录": "login_expired",
        "掉线": "login_expired",
        "need_captcha": "need_captcha", "需要验证码": "need_captcha", "验证码": "need_captcha",
        "captcha": "need_captcha", "短信验证": "need_captcha",
        # ★ v1.0.15：点赞/收藏受限（用户原话：「有的账号点赞超过上限会被抖音封禁；
        #   被封禁时希望操作账号库里那个账号有个小的点赞收藏被封禁的标识」）
        "like_blocked": "like_blocked", "点赞限制": "like_blocked", "点赞封禁": "like_blocked",
        "点赞收藏受限": "like_blocked", "点赞收藏被封禁": "like_blocked",
        "点赞被封禁": "like_blocked", "点赞受限": "like_blocked", "点赞失败": "like_blocked",
    }

    def account_flag(self, account: str = "", action: str = "list", reason: str = "",
                     flag: str = "search_blocked") -> dict:
        """查看 / 解除 / 手动打上账号标记。

        ★ v1.5.5：从"只有 search_blocked"扩展成**三个各自独立**的标记：
            · search_blocked（搜索不可用（502））—— 连续两次搜索都撞 502 时自动打；
            · login_expired （登录已失效）    —— 跑任务时发现没登录时自动打；
            · need_captcha   （需要验证码）    —— ★ 评论时弹出验证码时自动打（人工处理后再用）。
        ★ v1.0.15：再加一个**独立**标记：
            · like_blocked   （点赞收藏受限）  —— 点赞/收藏连续失败 或 页面出现
              「操作频繁/请稍后再试/点赞失败/无法点赞/账号异常/被限制」这类文案时自动打；
              带它的账号跑任务时**跳过点赞与收藏**（评论照常），某次成功会自动清除。
        参数 flag 不填 = search_blocked（保持老行为）。
        """
        from ..accounts_store import FLAG_LABELS

        name = self.FLAG_ALIASES.get(str(flag or "").strip().lower(), str(flag or "").strip())
        if name not in FLAG_LABELS:
            return {
                "ok": False,
                "error": (f"不认识的标记：{flag}（可用：search_blocked / login_expired / "
                          f"need_captcha / like_blocked）"),
            }
        label = FLAG_LABELS.get(name, name)
        act = (action or "list").strip().lower()
        accounts = self.store.list()

        def _hit() -> list[dict]:
            out = []
            for i, a in enumerate(accounts, 1):
                rec = a.flag(name)
                if not rec:
                    continue
                out.append(
                    {"序号": i, "id": a.id, "nickname": a.display_name(),
                     "since": rec.get("since"), "reason": rec.get("reason"),
                     "count": rec.get("count")}
                )
            return out

        if act in ("list", "show", "查看", "列表"):
            items = _hit()
            if not items:
                return {
                    "ok": True, "flag": name, "count": 0, "accounts": [],
                    "message": f"现在没有账号被标记「{label}」。",
                }
            names = "、".join(f"{it['nickname']}（{it['id']}）" for it in items)
            return {
                "ok": True, "flag": name, "count": len(items), "accounts": items,
                "message": (
                    f"有 {len(items)} 个账号被标记「{label}」：{names}。"
                    + ("需要搜索抖音号的任务会跳过它们（关注流/个人主页/首页不受影响）。"
                       if name == "search_blocked" else
                       "跑任务时程序会自动跳过它们，直到标记被清除。")
                    + "要恢复就说「清除 xxx 的这个标记」。"
                ),
            }

        if act in ("clear", "unset", "remove", "解除", "清除"):
            token = (account or "").strip()
            if not token or token.lower() in ("all", "全部", "所有", "*"):
                picked = [a for a in accounts if a.flag(name)]
            else:
                picked = pick_accounts(token, self.store, self.log)
                picked = [a for a in picked if a.flag(name)]
            if not picked:
                return {"ok": True, "flag": name, "cleared": [], "message": f"没有需要解除的「{label}」标记。"}
            cleared = []
            for a in picked:
                if self.store.clear_flag(a.id, name):
                    cleared.append(a.display_name())
            return {
                "ok": True, "flag": name, "cleared": cleared,
                "message": f"已解除 {len(cleared)} 个账号的「{label}」标记：" + "、".join(cleared) + "。",
            }

        if act in ("set", "mark", "标记"):
            token = (account or "").strip()
            if not token:
                return {"ok": False, "error": "要标记哪个账号？给我 id / 昵称 / 序号"}
            picked = pick_accounts(token, self.store, self.log)
            if not picked:
                return {"ok": False, "error": f"账号库里没有「{token}」"}
            done = []
            for a in picked:
                if self.store.set_flag(a.id, name, reason or "用户手动标记"):
                    done.append(a.display_name())
            return {
                "ok": True, "flag": name, "flagged": done,
                "message": f"已把 {len(done)} 个账号标记为「{label}」：" + "、".join(done),
            }

        return {"ok": False, "error": f"不认识的操作：{action}（可用 list / clear / set）"}

    # ---------- 工具 5：浏览停留 ----------
    def browse(
        self,
        where: str = "following",
        accounts: Any = "all",
        seconds: int = 60,
        scroll: bool = True,
        mode: str = "sequential",
        max_parallel: int = 3,
        finish: bool = True,
    ) -> dict:
        picked = pick_accounts(accounts, self.store, self.log)
        if not picked:
            return {"ok": False, "error": "账号库里没有账号，先说一句「添加新账号」"}
        spec = resolve_target(where, targets_store=self.targets)
        parallel = str(mode or "").strip().lower() in ("parallel", "并发", "并行", "同时", "一起")
        ok, msg = self.manager.start_batch(
            account_ids=[a.id for a in picked],
            targets=[spec],
            actions=[],
            max_videos=1,
            dry_run=True,
            parallel=parallel,
            max_parallel=max(1, int(max_parallel or 3)),
            kind="browse",
            stay_seconds=max(1, int(seconds or 60)),
            scroll=bool(scroll),
            finish=bool(finish),
        )
        if not ok:
            return {"ok": False, "error": msg}
        return {
            "ok": True,
            "message": msg,
            "where": spec,
            "seconds": max(1, int(seconds or 60)),
            "accounts": [{"id": a.id, "nickname": a.display_name()} for a in picked],
            "parallel": parallel,
            "note": "只是打开页面停留，不会点赞/收藏/评论；可以随时点停止",
        }

    # ---------- 工具 6：看控制台 ----------
    def _recent_logs(self, lines: int = 8) -> list[str]:
        try:
            all_lines, _total = self.manager.log_buffer.since(0)
            return [ln for ln in all_lines[-lines:] if ln.strip()]
        except Exception:  # noqa: BLE001
            return []

    def get_console(self) -> dict:
        snap = self.manager.snapshot()
        cfg = self.manager.cfg
        from ..accounts_store import FLAG_LOGIN_EXPIRED
        from ..login_state import state_summary

        accounts = [
            {
                "id": a.id,
                "nickname": a.display_name(),
                "has_login": a.profile_dir.exists(),
                "runs": a.runs,
                "last_used_at": a.last_used_at,
                "last_result": a.last_result,
                # ★ v1.5.4：登录态标记 + 快照概况（控制台那行小字显示的就是这些）
                "login_expired": a.flag(FLAG_LOGIN_EXPIRED) is not None,
                "login_backup": state_summary(a.profile_dir),
            }
            for a in self.store.list()
        ]
        expired_names = [a["nickname"] for a in accounts if a["login_expired"]]
        return {
            "ok": True,
            "账号库": accounts,
            "登录态提示": (
                f"⚠ 有 {len(expired_names)} 个账号登录态已失效：" + "、".join(expired_names)
                + "（控制台账号行有「⚠ 登录已失效」小字 + 「🔑 重新登录」按钮；"
                  "也可以直接让我执行 login_account）"
                if expired_names else "所有账号登录态正常（每天首次运行会自动把登录态快照到 accounts/<id>/state_backup/）"
            ),

            "当前任务": {
                "在跑": bool(snap.get("running")),
                "模式": snap.get("mode") or "",
                "账号": snap.get("account_name") or "",
                "进度": snap.get("progress") or "",
                "目标": snap.get("target") or "",
                # ★ v1.5.7（任务 21）：正在等验证码时这里就是「⏳ 等待验证码（还剩 XX 秒）」
                "等待验证码": snap.get("captcha_waiting") or "",
                "验证码提示": snap.get("captcha_hint") or "",
                "上次结果": snap.get("result") or "",
                "上次说明": snap.get("message") or "",
                "并行": snap.get("parallel"),
            },
            "当前设置": {
                "作品来源": cfg.target.source,
                "目标": cfg.target.query,
                "每个账号处理条数": cfg.actions.max_videos,
                "动作": cfg.enabled_actions(),
                "跳过置顶作品": cfg.target.skip_pinned,
                "进作品后先看几秒": [cfg.delays.watch_min, cfg.delays.watch_max],
                "动作间隔秒": [cfg.delays.between_actions_min, cfg.delays.between_actions_max],
                # ★ v1.5.2：点赞/收藏/评论各自的前置观看时长（单位三行共用）
                "观看时长单位": cfg.actions.pre_wait_unit_name(),
                "点赞前观看": list(cfg.actions.pre_wait_range("like")),
                "收藏前观看": list(cfg.actions.pre_wait_range("collect")),
                "评论前观看": list(cfg.actions.pre_wait_range("comment")),
                "做完多少秒后复查": cfg.delays.reverify_after,
                # ★ v1.5.7（任务 21）：检测到验证码时**不关页面**、停在这一页等你手动输入的秒数
                "验证码等待秒数": getattr(cfg.actions, "captcha_wait_seconds", 120),
                "验证码等待时保持页面原样": bool(getattr(cfg.actions, "captcha_keep_page", True)),
                # ★ v1.5.10（任务 22）：滑块验证码「强制弹窗」提醒（只弹触发验证码的那个账号）
                "滑块验证提醒间隔秒": getattr(cfg.actions, "captcha_popup_interval", 20),
                "滑块验证提醒最多几次": getattr(cfg.actions, "captcha_popup_max", 3),
                "遇到验证等多久": getattr(cfg.actions, "verify_wait_seconds", 0),
                "等扫码秒数": cfg.login.timeout_seconds,
                "评论素材": cfg.comments.file,
                # ★ v1.5.4 / ★ v1.5.9 / ★ v1.0.2：推荐功能（唯一开关 = recommend_click_enabled）
                "推荐功能": bool(
                    getattr(cfg.actions, "recommend_click_on", lambda: False)()
                ),
                "推荐功能说明": (
                    "★ v1.0.4：勾选后，每个作品：① 用快捷键 K 关闭自动连播（固定在当前作品）→ "
                    "② 等 recommend_press_wait 秒（默认 5）→ ③ **按一次快捷键 P 完成推荐，按完立刻结束"
                    "（不再点任何东西、不再开 ⋯ 菜单、也不再点视频画面，避免把推荐取消/把视频暂停）**；"
                    "只有按 P 完全没反应才走**一次**兜底（作者上方「点击推荐」→ ⋯ 菜单「推荐」）→ "
                    "④ 点赞/收藏/评论（评论：先点「点赞与收藏中间」的评论区，没打开才按 X）；"
                    "不勾选：不关连播、不改定位、顺序也不变（与旧版一致）"
                ),
                "按P推荐前等待秒": getattr(cfg.actions, "recommend_press_wait_seconds", lambda: 5.0)(),
                # ★ v1.0.9（本次）：「只盯新作品（最近 N 小时）」（v1.0.6 的循环监测，判定依据改了）
                "只盯新作品": bool(getattr(cfg.actions, "new_works_on", lambda: False)()),
                "只盯新作品-小时阈值": getattr(cfg.actions, "new_works_max_age_hours_value", lambda: 2.0)(),
                "只盯新作品-一轮最多看几条": getattr(cfg.actions, "new_works_scan_count_value", lambda: 3)(),
                "新作品模式运行分钟数": getattr(cfg.actions, "new_works_minutes_value", lambda: 0.0)(),
                "新作品模式说明": (
                    "★ v1.0.9：勾选后按「**作品页左下角作者昵称右边的时间**」（如 `@昵称 · 14小时前`）"
                    "判断这条作品发出来多久了（与「每个账号处理条数」无关）："
                    "用**推荐方式**进目标主页 → 从列表最上面开始点开作品 → 读左下角作者行的时间 → "
                    "**年龄小时数 <= 小时阈值（= actions.new_works_max_age_hours，默认 2，可填小数如 0.5）"
                    "且该作品没做过** → 对它做「推荐+点赞+收藏+评论」（按 P 只按一次、点赞/收藏先读状态只点一次）；"
                    "太旧 → **跳过这一条**继续看下一条，最多看 actions.new_works_scan_count（默认 3）条；"
                    "时间看不懂 → **不做**（原文记进日志）。"
                    "做完回大厅进推荐页浏览（=检测间隔，每 30 秒滑一个、不互动）→ 时间到再检测；"
                    "多个目标**轮流盯**；做过的作品记在 data/new_works_state.json，**不重复做**。"
                    "小时阈值填 0/负数 = **回退旧的「是否今天」日历判定**；"
                    "运行分钟数 = actions.new_works_minutes，**0 = 不限时（直到点「⏹ 停止运行」）**"
                ),
                # ★ v1.5.9 已废弃：字段还在，但不再影响流程（只是读出来给用户看）
                "进主页新开标签页（已废弃）": bool(getattr(cfg.actions, "recommend_tab", lambda: True)()),
                "登录态自动备份": bool(getattr(cfg.browser, "login_backup_enabled", True)),
                "登录态快照保留份数": getattr(cfg.browser, "login_backup_keep", 5),
                "登录态快照间隔小时": getattr(cfg.browser, "login_backup_interval_hours", 24),
            },
            "最近日志": self._recent_logs(8),
            "可改的设置": self.manager.cfg.writable_keys()[:40],
        }

    # ---------- 工具 7：读日志 ----------
    def read_logs(self, lines: int = 60) -> dict:
        n = max(1, min(int(lines or 60), 300))
        try:
            all_lines, total = self.manager.log_buffer.since(0)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}
        tail = [ln for ln in all_lines[-n:]]
        return {"ok": True, "行数": len(tail), "日志": tail, "说明": "这是运行日志的最后几行"}

    # ---------- 工具 8：改设置 ----------
    def update_settings(self, changes: dict) -> dict:
        if not changes:
            return {"ok": False, "error": "没给要改的内容"}
        # ★ 简写：delays.watch=8 → watch_min=watch_max=8（"精确到某一秒"）
        alias = {
            "delays.watch": ("delays.watch_min", "delays.watch_max"),
            "delays.between_actions": ("delays.between_actions_min", "delays.between_actions_max"),
            "delays.long_pause": ("delays.long_pause_min", "delays.long_pause_max"),
            "delays.typing": ("delays.typing_min", "delays.typing_max"),
            # ★ 间隔（每条作品之后 / 回大厅闲逛）：写一个值就是 min=max 固定间隔
            "actions.gap" : ("actions.gap_min", "actions.gap_max"),
            "actions.gap_seconds": ("actions.gap_min", "actions.gap_max"),
            "actions.gap_minutes": ("actions.gap_min", "actions.gap_max"),
            "actions.lobby_idle": ("actions.lobby_idle_min", "actions.lobby_idle_max"),
            # ★ v1.5.2：分动作"前置观看时长"——写一个值就是"这个动作前固定看这么久"
            "actions.pre_like": ("actions.pre_like_min", "actions.pre_like_max"),
            "actions.pre_collect": ("actions.pre_collect_min", "actions.pre_collect_max"),
            "actions.pre_comment": ("actions.pre_comment_min", "actions.pre_comment_max"),
            "actions.pre_like_seconds": ("actions.pre_like_min", "actions.pre_like_max"),
            "actions.pre_collect_seconds": ("actions.pre_collect_min", "actions.pre_collect_max"),
            "actions.pre_comment_seconds": ("actions.pre_comment_min", "actions.pre_comment_max"),
        }
        expanded: dict = {}
        for k, v in dict(changes).items():
            if k in alias:
                for real in alias[k]:
                    expanded[real] = v
            elif k in ("actions.pre_wait", "actions.pre_watch", "actions.pre_wait_seconds"):
                # 三个动作一起设成"看这么久"（单位由 pre_wait_unit 决定）
                for real in ("actions.pre_like_min", "actions.pre_like_max",
                             "actions.pre_collect_min", "actions.pre_collect_max",
                             "actions.pre_comment_min", "actions.pre_comment_max"):
                    expanded[real] = v
            elif k in ("actions.pre_wait_range", "actions.pre_watch_range") and isinstance(v, (list, tuple)) and len(v) == 2:
                # 一次给一对：{"actions.pre_wait_range": [8, 20]} = 三个动作都用这个区间
                for pre in ("pre_like", "pre_collect", "pre_comment"):
                    expanded[f"actions.{pre}_min"], expanded[f"actions.{pre}_max"] = v[0], v[1]
            elif k == "actions.pre_wait_unit":
                # "minute" / "分钟" / "min" 都认；其余一律 second
                t = str(v or "").strip().lower()
                expanded[k] = "minute" if t in ("minute", "minutes", "min", "m", "分钟", "分") else "second"
            elif k in ("actions.pre_like_unit", "actions.pre_collect_unit", "actions.pre_comment_unit"):
                # 单位是三个动作共用的：无论点名哪个，都写 pre_wait_unit（并在返回里说明）
                t = str(v or "").strip().lower()
                expanded["actions.pre_wait_unit"] = (
                    "minute" if t in ("minute", "minutes", "min", "m", "分钟", "分") else "second"
                )
            elif k == "actions.gap_unit":
                # "minute" / "分钟" / "min" 都认
                t = str(v or "").strip().lower()
                expanded[k] = "minute" if t in ("minute", "min", "m", "分钟", "分") else "second"
            elif k in ("actions.prebrowse_unit", "actions.prebrowse_unit_name"):
                # ★ v1.5.3：搜索前预热浏览的单位（second / minute）
                t = str(v or "").strip().lower()
                expanded["actions.prebrowse_unit"] = (
                    "minute" if t in ("minute", "minutes", "min", "m", "分钟", "分") else "second"
                )
            elif k in ("actions.prebrowse", "actions.prebrowse_range", "actions.prebrowse_watch") and isinstance(v, (list, tuple)) and len(v) == 2:
                # 一次给一对：{"actions.prebrowse_range": [8, 20]}
                expanded["actions.prebrowse_min"], expanded["actions.prebrowse_max"] = v[0], v[1]
            elif k in ("actions.prebrowse", "actions.prebrowse_seconds", "actions.prebrowse_minutes"):
                # 写一个值 = 固定这个时长（单位由 prebrowse_unit 决定，默认秒）
                expanded["actions.prebrowse_min"] = v
                expanded["actions.prebrowse_max"] = v
            elif k == "actions.quality_sd":
                expanded[k] = bool(v) if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on", "是", "开")
            elif k == "actions.mute_by_default":
                expanded[k] = bool(v) if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on", "是", "开")
            # ★ v1.5.7（任务 21）：验证码等待秒数 —— 说「验证码等我 3 分钟」→ 180
            elif k == "actions.captcha_wait_seconds":
                expanded["actions.captcha_wait_seconds"] = _minutes_or_seconds(v)
            elif k in ("actions.captcha_wait", "actions.captcha_wait_minutes", "actions.captcha_wait_time"):
                # 带 _minutes 的写法按**分钟**算；其余按秒
                expanded["actions.captcha_wait_seconds"] = _minutes_or_seconds(
                    v, force_unit="minute" if k.endswith("_minutes") else ""
                )
            elif k in ("actions.captcha_keep_page", "actions.captcha_keep"):
                expanded["actions.captcha_keep_page"] = (
                    bool(v) if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on", "是", "开")
                )
            # ★ v1.5.10（任务 22）：滑块验证码提醒的"间隔 / 次数"
            #   用户说「验证码每 30 秒提醒一次，最多 5 次」→ 这两个键
            elif k in ("actions.captcha_popup_interval", "actions.captcha_popup_every",
                       "actions.captcha_popup_seconds", "actions.captcha_popup_gap"):
                try:
                    every = float(v)
                except Exception:  # noqa: BLE001
                    every = None      # 填的不是数字 → 原样交给 write_values 去报错，别把整批设置搞挂
                if every is None:
                    expanded["actions.captcha_popup_interval"] = v
                else:
                    expanded["actions.captcha_popup_interval"] = min(max(every, 1.0), 600.0)
            elif k in ("actions.captcha_popup_max", "actions.captcha_popup_times",
                       "actions.captcha_popup_count", "actions.captcha_popup_num"):
                try:
                    times = int(float(v))
                except Exception:  # noqa: BLE001
                    times = None
                if times is None:
                    expanded["actions.captcha_popup_max"] = v
                else:
                    expanded["actions.captcha_popup_max"] = min(max(times, 0), 20)
            # ★ v1.5.4 / ★ v1.5.9 / ★ v1.0.2「推荐功能」：勾选 = 关连播 → 等 N 秒 → 按 P（再点赞收藏评论）
            elif k in (
                "actions.recommend_click_enabled", "actions.recommend_click",
                "actions.recommend", "actions.recommend_enabled",
            ):
                expanded["actions.recommend_click_enabled"] = (
                    bool(v) if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on", "是", "开")
                )
            # ★ v1.0.2（本次新增）：按 P 推荐之前先等多少秒（用户确认 = 5 秒）
            elif k in (
                "actions.recommend_press_wait", "actions.recommend_wait_seconds",
                "actions.recommend_press_delay",
            ):
                try:
                    secs = float(v)
                except (TypeError, ValueError):
                    secs = 5.0
                if secs != secs or secs < 0:
                    secs = 5.0
                expanded["actions.recommend_press_wait"] = min(max(secs, 0.0), 120.0)
            # ★ v1.5.9：下面两个字段**已废弃**（不再影响流程）—— 仍然接受写入，
            #   这样老脚本/智能体写它们不会报错，只是没有任何效果。
            elif k in ("actions.recommend_new_tab", "actions.recommend_tab"):
                expanded["actions.recommend_new_tab"] = (
                    bool(v) if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on", "是", "开")
                )
            elif k in ("actions.recommend_click_wait", "actions.recommend_wait"):
                try:
                    expanded["actions.recommend_click_wait"] = float(v)
                except (TypeError, ValueError):
                    expanded["actions.recommend_click_wait"] = 1.5
            # ★ v1.0.6（本次）：「只盯今天的新作品」循环监测模式
            #   用户说「只盯今天的新作品，跑 2 小时；不设时间就一直跑」→ 这两个键
            elif k in (
                "actions.new_works_mode_enabled", "actions.new_works", "actions.new_works_mode",
                "actions.only_new_works", "actions.today_new_works",
            ):
                expanded["actions.new_works_mode_enabled"] = (
                    bool(v) if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on", "是", "开")
                )
            elif k in (
                "actions.new_works_minutes", "actions.new_works_minute",
                "actions.new_works_duration", "actions.new_works_run_minutes",
            ):
                # 分钟数；**0 / 留空 / 写坏 = 不限时**（直到手动停止）
                try:
                    mins = float(v)
                except (TypeError, ValueError):
                    mins = 0.0
                if mins != mins or mins < 0:
                    mins = 0.0
                expanded["actions.new_works_minutes"] = min(mins, 10080.0)
            elif k in ("actions.new_works_run_hours", "actions.new_works_duration_hours"):
                # 「**运行** 2 小时」→ 120 分钟（注意：这是"跑多久"，不是"作品多新"）
                try:
                    hrs = float(v)
                except (TypeError, ValueError):
                    hrs = 0.0
                if hrs != hrs or hrs < 0:
                    hrs = 0.0
                expanded["actions.new_works_minutes"] = min(hrs * 60.0, 10080.0)
            # ★ v1.0.9（本次）：小时阈值 —— 「只看 3 小时内发的」→ 3
            #   别名（用户点名）：new_works_hours / new_works_max_age / new_works_max_age_hours
            elif k in (
                "actions.new_works_max_age_hours", "actions.new_works_hours",
                "actions.new_works_max_age", "actions.new_works_max_age_hour",
                "actions.new_works_within_hours", "actions.new_works_recent_hours",
            ):
                try:
                    hrs = float(v)
                except (TypeError, ValueError):
                    hrs = 2.0
                if hrs != hrs:            # NaN
                    hrs = 2.0
                if hrs < 0:
                    hrs = 0.0
                # **0 = 回退旧的"今天"判定**（不是"不限时"）；上限夹到 1 年
                expanded["actions.new_works_max_age_hours"] = min(hrs, 8760.0)
            elif k in ("actions.new_works_scan_count", "actions.new_works_scan"):
                try:
                    n = int(float(v))
                except (TypeError, ValueError):
                    n = 3
                expanded["actions.new_works_scan_count"] = max(1, min(n, 50))
            # ★ v1.5.4 登录态快照
            elif k in ("browser.login_backup", "browser.login_backup_enabled"):
                expanded["browser.login_backup_enabled"] = (
                    bool(v) if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on", "是", "开")
                )
            elif k in ("browser.login_backup_keep", "browser.login_backup_count"):
                try:
                    expanded["browser.login_backup_keep"] = max(1, int(float(v)))
                except (TypeError, ValueError):
                    expanded["browser.login_backup_keep"] = 5
            elif k == "browser.use_gpu":
                want = bool(v) if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on", "是", "开")
                expanded["browser.use_gpu"] = want
                if want:
                    # ★ v1.5.3：GPU 加速与省内存模式**互斥** → 勾 GPU 时自动关掉省内存
                    expanded["browser.low_memory"] = False
            elif k == "browser.low_memory":
                want = bool(v) if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on", "是", "开")
                expanded["browser.low_memory"] = want
                if want:
                    expanded["browser.use_gpu"] = False
            elif k == "actions.gap_range" and isinstance(v, (list, tuple)) and len(v) == 2:
                # 也允许一次给一对：{"actions.gap_range": [2, 5]}
                expanded["actions.gap_min"], expanded["actions.gap_max"] = v[0], v[1]
            else:
                expanded[k] = v
        changes = expanded
        from ..config import Config

        cfg = self.manager.cfg
        applied, failed = cfg.write_values(changes)
        if applied:
            fresh = Config.load(cfg.source_path)  # 立刻生效
            self.manager.cfg = fresh
            self.cfg = fresh
        return {
            "ok": bool(applied),
            "已生效": applied,
            "失败": failed,
            "提示": "设置已经写进 config.yaml 并立刻生效" if applied else "没有改动生效，看看失败原因",
        }

    # ---------- 工具 9：跑任务 ----------
    def run_task(
        self,
        target: Any = "",
        targets: Any = None,
        actions: list[str] | None = None,
        accounts: Any = "all",
        count: int = 5,
        dry_run: bool = False,
        mode: str = "sequential",
        max_parallel: int = 3,
        force: bool = False,
        order: str = "account",
        kind: str = "",
    ) -> dict:
        acts = [a for a in (actions or []) if a in ("like", "collect", "comment")]
        # ★ v1.0.6：「只盯今天的新作品」循环监测模式（kind="new_works"）——
        #   一个操作号轮流盯多个目标，只做**今天发布的新作品**；不勾动作也能跑
        #   （那时候只检测 + 推荐页浏览等待）。
        _kind = str(kind or "").strip().lower()
        new_works = _kind in ("new_works", "new-works", "newworks", "today_new", "today",
                              "今天的新作品", "新作品", "只盯今天的新作品", "只盯新作品")
        if not acts and not new_works:
            return {"ok": False, "error": "actions 至少要有一个：like / collect / comment"}

        picked = pick_accounts(accounts, self.store, self.log)
        if not picked:
            return {"ok": False, "error": "账号库里没有账号，请先添加账号（说一句「添加新账号」就行）"}

        # ★ 支持一次操作多个目标：target 可以是一串，或者用 targets 传列表
        raw_list: list[str] = []
        if isinstance(targets, (list, tuple)):
            raw_list.extend([str(x) for x in targets if str(x).strip()])
        elif isinstance(targets, str) and targets.strip():
            raw_list.extend([x.strip() for x in re.split(r"[,，、;；\\n]+", targets) if x.strip()])
        if isinstance(target, (list, tuple)):
            raw_list.extend([str(x) for x in target if str(x).strip()])
        elif isinstance(target, str) and target.strip():
            # 兼容"一次给好几个目标"的写法：逗号 / 顿号 / 分号 / 换行 分隔
            parts = [x.strip() for x in re.split(r"[,，、;；\n]+", target) if x.strip()]
            raw_list.extend(parts or [target.strip()])
        # 去重但保持顺序
        seen_q = set()
        raw_list = [x for x in raw_list if not (x in seen_q or seen_q.add(x))]
        if not raw_list:
            return {"ok": False, "error": "没给目标：请提供抖音号、主页链接、短链或作品链接"}

        specs = []
        for one in raw_list:
            # ★ "所有目标账号 / 全部目标 / all" = 目标库里的每一个目标（不是去搜 "all"）
            if str(one).strip().lower() in ("all", "全部", "所有", "所有目标", "全部目标", "*", "目标库"):
                expanded = expand_target_set("all", self.targets)
                if not expanded:
                    return {"ok": False, "error": "目标账号库是空的：先用「＋ 添加目标」录几个目标"}
                for q in expanded:
                    specs.append({"source": "search", "query": q})
                continue
            spec = resolve_target(one, count, targets_store=self.targets)
            if spec["source"] == "search" and not spec["query"]:
                return {"ok": False, "error": f"目标「{one}」没给抖音号 / 链接"}
            specs.append(spec)
        # 去重（同一个目标别跑两遍）
        _seen: set = set()
        specs = [s for s in specs if not ((s.get("source"), s.get("query")) in _seen or _seen.add((s.get("source"), s.get("query"))))]

        parallel = str(mode or "").strip().lower() in ("parallel", "并发", "并行", "同时", "一起")
        ok, msg = self.manager.start_batch(
            account_ids=[a.id for a in picked],
            targets=specs,
            actions=acts,
            max_videos=max(1, int(count or 5)),
            dry_run=bool(dry_run),
            parallel=parallel,
            max_parallel=max(1, int(max_parallel or 3)),
            force=bool(force),
            order=str(order or "account"),
            kind="new_works" if new_works else "task",
        )
        if not ok:
            return {"ok": False, "error": msg}
        return {
            "ok": True,
            "message": msg,
            "targets": specs,
            "actions": acts,
            "accounts": [{"id": a.id, "nickname": a.display_name()} for a in picked],
            "count": max(1, int(count or 5)),
            "dry_run": bool(dry_run),
            "parallel": parallel,
            "kind": "new_works" if new_works else "task",
            "note": "任务已在后台开始；可以用 task_status 查进度，运行细节在网页日志里实时显示"
            + ("（新作品模式：只做「最近 actions.new_works_max_age_hours 小时内发的」作品"
               "（作品页左下角作者行的时间），运行分钟数=actions.new_works_minutes，0=不限时）"
               if new_works else ""),
        }

    # ---------- 工具 4：看状态 ----------
    def task_status(self) -> dict:
        snap = self.manager.snapshot()
        return {"ok": True, **snap, "now": time.strftime("%H:%M:%S")}

    # ---------- 工具 5：停止（★ v1.5.3：可以只停某一个账号） ----------
    def stop_task(self, account: str = "") -> dict:
        token = (account or "").strip()
        if not token:
            ok, msg = self.manager.stop()
            return {"ok": ok, "message": msg, "stopped": "全部"}
        picked = pick_accounts(token, self.store, self.log)
        if not picked:
            return {"ok": False, "error": f"账号库里没有「{token}」"}
        results = []
        any_ok = False
        for acc in picked:
            ok, msg = self.manager.stop_account(acc.id)
            any_ok = any_ok or ok
            results.append(f"{acc.display_name()}：{msg}")
        return {
            "ok": any_ok,
            "stopped": [a.display_name() for a in picked] if any_ok else [],
            "message": "；".join(results) + "（其它账号继续跑）",
        }

    # ---------- ★ v1.5.3 工具：一键全自动（和控制台按钮一样） ----------
    def auto_all(
        self,
        count: int = 0,
        mode: str = "sequential",
        max_parallel: int = 3,
        dry_run: bool = False,
        actions: list | None = None,
    ) -> dict:
        """账号库全部账号 × 目标库全部目标，每个目标处理最新 count 条作品。"""
        if self.targets is None:
            return {"ok": False, "error": "目标账号库没初始化"}
        accounts = self.store.list()
        if not accounts:
            return {"ok": False, "error": "账号库里没有账号，先说一句「添加新账号」"}
        items = self.targets.list()
        if not items:
            return {"ok": False, "error": "目标库里没有目标，先说一句「把某个抖音号加进目标」"}
        try:
            n = int(count or 0)
        except (TypeError, ValueError):
            n = 0
        if n <= 0:
            try:
                n = int(getattr(self.cfg.actions, "auto_all_count", 3) or 3)
            except Exception:  # noqa: BLE001
                n = 3
        n = max(1, min(20, n))
        acts = [a for a in (actions or ["like", "collect", "comment"]) if a in ("like", "collect", "comment")]
        if not acts:
            return {"ok": False, "error": "actions 至少要有一个：like / collect / comment"}
        # 顺手把「每个目标几条」写回 config.yaml，控制台那个输入框也能看到同一个数
        try:
            self.update_settings({"actions.auto_all_count": n, "actions.max_videos": n})
        except Exception:  # noqa: BLE001
            pass
        parallel = str(mode or "").strip().lower().startswith("par")
        tgt_list = [{"source": "search", "query": (t.url or t.douyin_id or t.display_name())} for t in items]
        ok, msg = self.manager.start_batch(
            account_ids=[a.id for a in accounts],
            targets=tgt_list,
            actions=acts,
            max_videos=n,
            dry_run=bool(dry_run),
            parallel=parallel,
            max_parallel=max(1, int(max_parallel or 3)),
            order="account",
        )
        if not ok:
            return {"ok": False, "error": msg}
        return {
            "ok": True,
            "accounts": len(accounts),
            "targets": len(tgt_list),
            "count": n,
            "actions": acts,
            "parallel": parallel,
            "message": (
                f"🚀 一键全自动已启动：{len(accounts)} 个账号 × {len(tgt_list)} 个目标，"
                f"每个目标处理最新 {n} 条作品，动作={'、'.join(acts)}，"
                f"{'并行（最多 ' + str(max(1, int(max_parallel or 3))) + ' 个窗口）' if parallel else '依次执行'}。"
                "做完一个目标会回大厅推荐页浏览一会儿。"
            ),
        }

    # ---------- ★ v1.4.6 工具：养号 + 新作品监测 ----------
    def _monitor_manager(self):
        """拿养号监测管理器（界面已建好就直接用；没有就自己建一个）。"""
        if getattr(self, "monitor", None) is not None:
            return self.monitor
        try:
            from ..monitor import MonitorManager

            self.monitor = MonitorManager(self.cfg, self.log, self.store, targets=self.targets)
        except Exception as exc:  # noqa: BLE001
            self.log.debug("建养号监测管理器失败：%s", exc)
            return None
        return self.monitor

    def monitor_task(
        self,
        action: str = "status",
        account: str = "",
        target: str = "",
        browse_minutes: float = 3.0,
        browse_max_minutes: float = 0.0,
        lobby_minutes: float = 2.0,
        lobby_max_minutes: float = 0.0,
        check_interval_minutes: float = 30.0,
        browse_limit: int = -1,
        stop_mode: str = "manual",
        duration_minutes: float = 0.0,
        actions=None,
    ) -> dict:
        """养号 + 新作品监测：start / stop / status / config。

        ★ v1.4.8：browse_limit = 每轮最多浏览几条作品（默认 5；0 = 不限）。
        不传（-1）就用 config.yaml 里 monitor.browse_limit 的值。
        """
        from ..monitor import MonitorConfig, config_browse_limit

        mgr = self._monitor_manager()
        if mgr is None:
            return {"ok": False, "error": "这个版本没有养号监测功能（monitor 模块不可用）"}
        act = (action or "status").strip().lower()

        def _limit(raw) -> int:
            """-1 / 空 → 跟 config.yaml 走；其余按填的数字（0 = 不限）。"""
            if raw in (None, "") or str(raw).strip() in ("", "-1"):
                try:
                    return config_browse_limit(self.cfg)
                except Exception:  # noqa: BLE001
                    return 5
            try:
                v = int(float(str(raw).strip()))
            except Exception:  # noqa: BLE001
                return 5
            return max(0, v)

        def _limit_cn(n: int) -> str:
            return "不限" if n <= 0 else f"{n} 条"

        limit_val = _limit(browse_limit)

        if act in ("status", "查看", "状态"):
            snap = mgr.snapshot()
            if not snap.get("running"):
                return {
                    "ok": True,
                    "running": False,
                    "message": (
                        "现在没有在养号监测。"
                        + (f"上一次：{snap.get('account_name')} → {snap.get('target')}（{snap.get('phase')}）"
                           if snap.get("started_at") else "")
                    ),
                    **snap,
                }
            mins = snap.get("last_check_ago_min")
            ago = "还没查过" if not snap.get("last_check_ts") else f"{mins:g} 分钟前"
            return {
                "ok": True,
                "running": True,
                "message": (
                    f"养号监测运行中：{snap.get('account_name')} 盯「{snap.get('target')}」，"
                    f"第 {snap.get('round')} 轮，上次检查 {ago}，最新作品 id={snap.get('latest_id') or '（还没有）'}，"
                    f"当前：{snap.get('phase')}；共发现过 {snap.get('new_works')} 条新作品"
                ),
                **snap,
            }

        if act in ("stop", "停止"):
            ok, msg = mgr.stop()
            return {"ok": ok, "message": msg}

        # start / config：先把参数凑成一个 MonitorConfig
        cfg_obj = None
        if act in ("start", "开始", "启动", "run"):
            picked = pick_accounts(account or "all", self.store, self.log)
            if not picked:
                return {"ok": False, "error": "账号库里没有账号，先添加/登录一个操作号（说「添加新账号」）"}
            if len(picked) > 1:
                return {
                    "ok": False,
                    "error": "养号监测一次只能用一个操作号，请指定一个（例如「让梅子好物盯着…」）",
                    "accounts": [a.display_name() for a in picked],
                }
            acc = picked[0]
            tgt = (target or "").strip()
            if not tgt and self.targets is not None:
                items = self.targets.list()
                if len(items) == 1:
                    t = items[0]
                    tgt = t.url or t.douyin_id or t.display_name()
            if not tgt:
                return {"ok": False, "error": "没说盯哪个目标：给个抖音号、主页链接或昵称（也可以先加进目标库）"}
            cfg_obj = MonitorConfig(
                account_id=acc.id,
                account_name=acc.display_name(),
                target_query=tgt,
                target_label=tgt,
                browse_min_minutes=float(browse_minutes or 3),
                browse_max_minutes=float(browse_max_minutes or browse_minutes or 3),
                lobby_min_minutes=float(lobby_minutes or 2),
                lobby_max_minutes=float(lobby_max_minutes or lobby_minutes or 2),
                check_interval_minutes=float(check_interval_minutes or 30),
                browse_limit=limit_val,
                stop_mode=str(stop_mode or "manual"),
                duration_minutes=float(duration_minutes or 0),
                actions=[a for a in (actions or ["like", "collect", "comment"]) if a in ("like", "collect", "comment")],
            ).normalized()
            if self.manager is not None and getattr(self.manager.state, "running", False):
                return {"ok": False, "error": "现在有任务在跑，等它结束（或点「停止运行」）再开养号监测"}
            ok, msg = mgr.start(cfg_obj, base_cfg=self.cfg, config_path=self.cfg.source_path)
            if not ok:
                return {"ok": False, "error": msg}
            return {
                "ok": True,
                "message": msg + "　发现新作品会自动点赞收藏评论，可以在控制台「🌱 养号监测」里看状态或停止。",
                "config": {
                    "操作号": acc.display_name(),
                    "目标": tgt,
                    "浏览分钟": [cfg_obj.browse_min_minutes, cfg_obj.browse_max_minutes],
                    "每轮最多浏览": _limit_cn(cfg_obj.browse_limit),
                    "大厅分钟": [cfg_obj.lobby_min_minutes, cfg_obj.lobby_max_minutes],
                    "检测间隔分钟": cfg_obj.check_interval_minutes,
                    "停止方式": "手动停止" if cfg_obj.stop_mode == "manual" else f"定时 {cfg_obj.duration_minutes:g} 分钟",
                },
            }

        if act in ("config", "设置"):
            acc = pick_accounts(account or "all", self.store, self.log)
            one = acc[0] if acc else None
            tgt = (target or "").strip()
            cfg_obj = MonitorConfig(
                account_id=one.id if one else "",
                account_name=one.display_name() if one else "",
                target_query=tgt,
                target_label=tgt,
                browse_min_minutes=float(browse_minutes or 3),
                browse_max_minutes=float(browse_max_minutes or browse_minutes or 3),
                lobby_min_minutes=float(lobby_minutes or 2),
                lobby_max_minutes=float(lobby_max_minutes or lobby_minutes or 2),
                check_interval_minutes=float(check_interval_minutes or 30),
                browse_limit=limit_val,
                stop_mode=str(stop_mode or "manual"),
                duration_minutes=float(duration_minutes or 0),
            ).normalized()
            mgr.config = cfg_obj
            return {
                "ok": True,
                "config": {
                    "操作号": cfg_obj.account_name or "（没指定）",
                    "目标": tgt or "（没指定）",
                    "浏览分钟": [cfg_obj.browse_min_minutes, cfg_obj.browse_max_minutes],
                    "每轮最多浏览": _limit_cn(cfg_obj.browse_limit),
                    "大厅分钟": [cfg_obj.lobby_min_minutes, cfg_obj.lobby_max_minutes],
                    "检测间隔分钟": cfg_obj.check_interval_minutes,
                    "停止方式": "手动停止" if cfg_obj.stop_mode == "manual" else f"定时 {cfg_obj.duration_minutes:g} 分钟",
                },
                "message": "设置已记住（下次 start 不填参数就用这套）；说「开始监测」我就启动。",
            }

        return {"ok": False, "error": f"不认识的操作：{action}（可用 start / stop / status / config）"}

    def monitor_status(self) -> dict:
        """养号监测的持久化记录（重启后能接着监测的凭据）。"""
        from ..monitor import all_entries

        items = all_entries(self.cfg)
        if not items:
            return {"ok": True, "count": 0, "message": "还没有监测记录（data/monitor_state.json 是空的）"}
        lines = []
        for it in items:
            lines.append(
                f"{it.get('account_id', '?')} → {it.get('target_query', '?')}："
                f"最新作品 id={it.get('latest_id') or '（无）'}，上次检查 {it.get('checked_at') or '（未知）'}"
            )
        return {
            "ok": True,
            "count": len(items),
            "items": items,
            "message": "监测记录（重启软件后按这些接着监测）：\n" + "\n".join(lines),
        }

    def trash(self, action: str = "list", which: str = "") -> dict:
        """回收站：查看 / 恢复 / 彻底删除 / 清空。"""
        act = (action or "list").strip().lower()
        if act == "list":
            items = self.store.trash_list()
            if not items:
                return {"ok": True, "count": 0, "message": "回收站是空的"}
            lines = [f"{i}. {x['name']}（删除于 {x['deleted_at']}）" for i, x in enumerate(items, 1)]
            return {"ok": True, "count": len(items), "items": items, "message": "回收站里有：\n" + "\n".join(lines)}
        if act in ("purge_all", "clear"):
            ok, msg = self.store.purge_all()
            return {"ok": ok, "message": msg}
        target = (which or "").strip()
        if not target:
            return {"ok": False, "error": "要指定哪个账号（昵称 / id / 序号）"}
        hit = None
        for i, x in enumerate(self.store.trash_list(), 1):
            if target == str(i) or target == x["id"] or target in str(x["name"]):
                hit = x
                break
        if hit is None:
            return {"ok": False, "error": f"回收站里没找到「{target}」"}
        if act == "restore":
            ok, msg = self.store.restore(hit["id"])
            return {"ok": ok, "message": msg}
        if act == "purge":
            ok, msg = self.store.purge(hit["id"])
            return {"ok": ok, "message": msg}
        return {"ok": False, "error": f"不认识的操作：{action}"}

    def dashboard(self, day: str = "") -> dict:
        """数据面板：操作号今天做了多少次 + 目标号被做了多少条作品。

        「刷新数据」= 重新算一遍（每次都实时读账本和 state 文件，不做缓存）。
        """
        from .. import stats

        try:
            data = stats.collect(self.cfg, self.store.list(), self.targets.list() if self.targets else [], day=day)
            text = stats.text_report(self.cfg, self.store.list(), self.targets.list() if self.targets else [])
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"统计失败：{exc}"}
        return {
            "ok": True,
            "day": data["day"],
            "updated_at": data["updated_at"],
            "totals": data["totals"],
            "accounts": data["accounts"],
            "targets": data["targets"],
            "report": text,
            "message": "数据面板已刷新（实时统计，未使用缓存）",
        }

    def check_update(self, apply: bool = False) -> dict:
        """检查更新；apply=True 时直接更新（保留用户数据）。"""
        from .. import updater

        url = getattr(getattr(self.cfg, "update", None), "channel_url", "")
        info = updater.check_update(url, self.log)
        if not info.get("ok"):
            return {"ok": False, "error": info.get("error")}
        if not info.get("has_update"):
            return {
                "ok": True,
                "has_update": False,
                "message": f"已经是最新版本（{info.get('current')}）",
            }
        if not apply:
            return {
                "ok": True,
                "has_update": True,
                "current": info.get("current"),
                # ★ v1.0：给用户看的是 display（"1.0"）；latest 是通道版本（1.5.11），只用来比大小
                "latest": info.get("display") or info.get("latest"),
                "channel_version": info.get("latest"),
                "notes": info.get("notes"),
                "message": (
                    f"发现新版本 {info.get('display') or info.get('latest')}"
                    f"（当前 {info.get('current')}，{info.get('size_mb')} MB）。"
                    "要我直接更新吗？更新只替换程序，账号、目标库、常用问题、评论素材、设置都会保留。"
                ),
            }
        res = updater.launch_updater(url, self.log)
        if not res.get("ok"):
            return {"ok": False, "error": res.get("error") or str(res)}
        # ★ 和主程序点「检查更新」完全同一条路：启动独立更新器 → 主程序立刻退出
        #   （老版本在这里直接 update_now()，替换动作在本进程里做，Windows 覆盖不了运行中的 exe）
        try:
            import sys as _sys

            _sys.stdout.flush()
        except Exception:  # noqa: BLE001
            pass
        os._exit(0)
        return {
            "ok": True,
            "has_update": True,
            "version": info.get("display") or info.get("latest"),
            "channel_version": info.get("latest"),
            "message": (
                "已启动独立更新器（它有自己的进度窗口，不会跟着主程序消失），"
                "主程序现在关闭；更新完成后会问你要不要立刻重启。"
            ),
        }

    # ---------- 统一入口 ----------
    # ============================================================
    #  ★ v1.0.24：**登录账号系统**（打开软件的人，不是抖音操作号）
    #  权限都按"当前登录身份"判：开发程序员 = 管理员，其它人只能改自己。
    # ============================================================
    def _user_store(self):
        return users_mod.get_store()

    def _me(self) -> dict:
        """当前登录身份（users.json 里那一条）；没登录返回 {}。"""
        try:
            acc = users_mod.current_account()
            if not acc:
                return {}
            return self._user_store().get(acc) or {}
        except Exception:  # noqa: BLE001
            return {}

    def _is_dev(self) -> bool:
        return users_mod.is_developer((self._me() or {}).get("level"))

    def _refresh_self(self, account: str) -> None:
        """改的是自己 → 同步进程内身份（顶部栏/后续工具立刻看到新昵称）。"""
        if str(account) == users_mod.current_account():
            try:
                users_mod.set_current(self._user_store().get(account) or {})
            except Exception:  # noqa: BLE001
                pass

    # ---------- ★ v1.0.27：账号中心（在线走服务器，以服务器为准） ----------
    def _session(self) -> dict:
        try:
            from douyin_auto import accounts_api  # noqa: PLC0415

            return accounts_api.load_session()
        except Exception:  # noqa: BLE001
            return {}

    def _net_state(self) -> str:
        """在线 / 离线 / 没有会话（命令行或单测环境）。

        · `online`  —— 登录时服务器验证过（有 token）→ 账号改动**必须**走服务器；
        · `offline` —— 登录时连不上服务器（本地缓存登录）→ 改账号类操作**明确拒绝**；
        · `""`      —— 压根没有登录会话（`--selftest` / 智能体命令行 / 单测）→ 沿用本地行为。
        """
        sess = self._session()
        if not sess:
            return ""
        # 会话是"上一次登录"留下的：和当前身份对不上就当没有会话（否则会拿别人的在线状态
        # 去决定"要不要走服务器"，很容易误判）。
        cur = users_mod.current_account()
        if cur and str(sess.get("account") or "") and str(sess.get("account")) != cur:
            return ""
        if str(sess.get("mode")) == "online" and sess.get("token"):
            return "online"
        return "offline"

    @staticmethod
    def _offline_error(what: str = "这个操作") -> dict:
        return {
            "ok": False,
            "error": "当前离线，此操作需要联网（%s 必须由服务器统一生效）" % what,
            "offline": True,
            "need_network": True,
        }

    def _online_admin(self):
        """在线 + 开发程序员 → `(账号, 明文密码)`；否则 None。"""
        if self._net_state() != "online" or not self._is_dev():
            return None
        me = self._me() or {}
        acc = str(me.get("account") or "")
        try:
            pwd = self._user_store().plain_password(acc)
        except Exception:  # noqa: BLE001
            pwd = ""
        if not acc or not pwd:
            return None
        return acc, pwd

    def _server_rows(self):
        """在线拉服务器账号列表（成功 → list；失败 → None）。"""
        creds = self._online_admin()
        if creds is None:
            return None
        try:
            from douyin_auto import accounts_api  # noqa: PLC0415

            res = accounts_api.admin_users(creds[0], creds[1])
        except Exception:  # noqa: BLE001
            return None
        if not res.get("ok"):
            return None
        return list(res.get("users") or [])

    def _sync_after_server(self) -> None:
        """改完服务器 → 把最新数据写回本地缓存（离线兜底）。"""
        rows = self._server_rows()
        if rows is None:
            return
        try:
            from douyin_auto import accounts_api  # noqa: PLC0415

            accounts_api.sync_cache_from_server(rows, store=self._user_store())
        except Exception:  # noqa: BLE001
            pass

    def user_whoami(self) -> dict:
        me = self._me()
        if not me:
            return {"ok": False, "error": "还没有登录（请先在登录窗口用账号密码登录）"}
        return {
            "ok": True,
            "account": me["account"],
            "nickname": me["nickname"],
            "level": me["level"],
            "level_cn": users_mod.level_cn(me["level"]),
            "last_login": me["last_login"],
            "login_count": me["login_count"],
            "message": f"当前登录：{me['nickname']}（账号 {me['account']}，"
                       f"{users_mod.level_cn(me['level'])}等级，已登录 {me['login_count']} 次）",
        }

    def user_list(self) -> dict:
        if not self._is_dev():
            return {"ok": False, "error": users_mod.permission_error("查看所有账号（含明文密码）")}
        store = self._user_store()
        # ★ v1.0.27：在线 → 服务器为准（带在线状态/设备/最近心跳）
        server = self._server_rows() if self._net_state() == "online" else None
        rows = []
        if server is not None:
            for u in server:
                sessions = u.get("sessions") or []
                latest = sessions[0] if sessions else {}
                rows.append({
                    "account": u.get("account"),
                    "nickname": u.get("nickname"),
                    "level": u.get("level"),
                    "level_cn": users_mod.level_cn(u.get("level")),
                    "password": u.get("password"),
                    "avatar": u.get("avatar") or "",
                    "last_login": u.get("last_login") or "",
                    "login_count": int(u.get("login_count") or 0),
                    "online": bool(u.get("online")),
                    "last_beat": latest.get("last_beat") or "",
                    "device_id": latest.get("device_id") or "",
                    "host": latest.get("host") or "",
                    "ip": latest.get("ip") or "",
                    "history_count": len(u.get("login_history") or []),
                    "source": "server",
                })
            return {
                "ok": True,
                "count": len(rows),
                "accounts": rows,
                "source": "server",
                "message": f"共 {len(rows)} 个登录账号（服务器为准）：" + "、".join(
                    f"{r['nickname']}（{r['account']}{'｜在线' if r.get('online') else ''}）"
                    for r in rows),
            }
        for u in store.all():
            rows.append(
                {
                    "account": u["account"],
                    "nickname": u["nickname"],
                    "level": u["level"],
                    "level_cn": users_mod.level_cn(u["level"]),
                    "password": store.plain_password(u["account"]),
                    "avatar": u["avatar"],
                    "last_login": u["last_login"],
                    "login_count": u["login_count"],
                    "history_count": len(u.get("login_history") or []),
                    "source": "local",
                }
            )
        return {
            "ok": True,
            "count": len(rows),
            "accounts": rows,
            "message": f"共 {len(rows)} 个登录账号：" + "、".join(
                f"{r['nickname']}（{r['account']}）" for r in rows
            ),
        }

    def user_add(self, account: str, password: str = "", nickname: str = "",
                 level: str = "member") -> dict:
        if not self._is_dev():
            return {"ok": False, "error": users_mod.permission_error("新增账号")}
        state = self._net_state()
        if state == "offline":
            return self._offline_error("新增账号")
        store = self._user_store()
        if state == "online":
            creds = self._online_admin()
            if creds is None:
                return {"ok": False, "error": "在线模式下新增账号要由开发程序员调用服务器（拿不到管理员凭据）"}
            try:
                from douyin_auto import accounts_api  # noqa: PLC0415

                res = accounts_api.admin_user(
                    creds[0], creds[1], "add", str(account).strip(),
                    nickname=str(nickname or ""), level=str(level or "member"),
                    password=str(password or users_mod.DEFAULT_PASSWORD))
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": f"调用服务器失败：{exc}"}
            if not res.get("ok"):
                return {"ok": False, "error": str(res.get("error") or "服务器拒绝")}
            self._sync_after_server()
            return {"ok": True,
                    "message": str((res.get("data") or {}).get("message") or "已新增账号"),
                    "account": str(account).strip(), "count": store.count(),
                    "source": "server"}
        ok, msg = store.add(account, password or users_mod.DEFAULT_PASSWORD, nickname, level)
        if not ok:
            return {"ok": False, "error": msg}
        return {"ok": True, "message": msg, "account": str(account).strip(),
                "count": store.count()}

    def user_update(self, account: str = "", nickname: str | None = None,
                    level: str | None = None) -> dict:
        store = self._user_store()
        me = self._me()
        if not me:
            return {"ok": False, "error": "还没有登录（请先在登录窗口用账号密码登录）"}
        target = str(account or me["account"]).strip()
        dev = self._is_dev()
        if target != me["account"]:
            if not dev:
                return {"ok": False, "error": users_mod.permission_error("修改别人的账号")}
        if level is not None and not dev:
            return {"ok": False, "error": users_mod.permission_error("修改等级")}
        if nickname is None and level is None:
            return {"ok": False, "error": "要改什么？昵称还是等级？"}
        state = self._net_state()
        if state == "offline":
            return self._offline_error("修改账号")
        if state == "online":
            creds = self._online_admin()
            if creds is None:
                return {"ok": False, "error": "在线模式下改账号要由开发程序员调用服务器（拿不到管理员凭据）"}
            try:
                from douyin_auto import accounts_api  # noqa: PLC0415

                res = accounts_api.admin_user(creds[0], creds[1], "update", target,
                                              nickname=nickname, level=level)
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": f"调用服务器失败：{exc}"}
            if not res.get("ok"):
                return {"ok": False, "error": str(res.get("error") or "服务器拒绝")}
            self._sync_after_server()
            self._refresh_self(target)
            fresh = store.get(target) or {}
            return {"ok": True,
                    "message": str((res.get("data") or {}).get("message") or "已更新账号"),
                    "account": target, "nickname": fresh.get("nickname"),
                    "level": fresh.get("level"),
                    "level_cn": users_mod.level_cn(fresh.get("level")), "source": "server"}
        ok, msg = store.update(target, nickname=nickname, level=level)
        if not ok:
            return {"ok": False, "error": msg}
        self._refresh_self(target)
        fresh = store.get(target) or {}
        return {"ok": True, "message": msg, "account": target,
                "nickname": fresh.get("nickname"), "level": fresh.get("level"),
                "level_cn": users_mod.level_cn(fresh.get("level"))}

    def user_delete(self, account: str) -> dict:
        me = self._me()
        if not me or not self._is_dev():
            return {"ok": False, "error": users_mod.permission_error("删除账号")}
        target = str(account or "").strip()
        if not target:
            return {"ok": False, "error": "要删哪个账号？"}
        if target == me["account"]:
            return {"ok": False, "error": "不能删除自己（当前登录的账号）"}
        store = self._user_store()
        hit = store.get(target) or {}
        state = self._net_state()
        if state == "offline":
            return self._offline_error("删除账号")
        if state == "online":
            creds = self._online_admin()
            if creds is None:
                return {"ok": False, "error": "在线模式下删除账号要由开发程序员调用服务器（拿不到管理员凭据）"}
            try:
                from douyin_auto import accounts_api  # noqa: PLC0415

                res = accounts_api.admin_user(creds[0], creds[1], "delete", target)
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": f"调用服务器失败：{exc}"}
            if not res.get("ok"):
                return {"ok": False, "error": str(res.get("error") or "服务器拒绝")}
            self._sync_after_server()
            return {"ok": True,
                    "message": str((res.get("data") or {}).get("message") or "已删除账号"),
                    "deleted": {"account": target, "nickname": hit.get("nickname") or ""},
                    "remaining": store.accounts(), "source": "server"}
        ok, msg = store.delete(target, actor=me["account"])
        if not ok:
            return {"ok": False, "error": msg}
        return {"ok": True, "message": msg, "deleted": {"account": target,
                "nickname": hit.get("nickname") or ""},
                "remaining": store.accounts()}

    def user_set_password(self, account: str = "", new_password: str = "",
                          old_password: str | None = None) -> dict:
        store = self._user_store()
        me = self._me()
        target = str(account or (me or {}).get("account") or "").strip()
        if not target:
            return {"ok": False, "error": "还没有登录（请先在登录窗口用账号密码登录）"}
        if not str(new_password or ""):
            return {"ok": False, "error": "新密码不能为空"}
        dev = self._is_dev()
        if target != (me or {}).get("account") and not dev:
            return {"ok": False, "error": users_mod.permission_error("修改别人的密码")}
        state = self._net_state()
        if state == "offline":
            return self._offline_error("修改密码")
        if state == "online":
            creds = self._online_admin()
            if creds is None:
                return {"ok": False,
                        "error": "在线模式下改密码要由开发程序员调用服务器（拿不到管理员凭据）"}
            if target == (me or {}).get("account") and old_password is not None:
                if not store.verify(target, str(old_password)):
                    return {"ok": False, "error": "旧密码不对"}
            try:
                from douyin_auto import accounts_api  # noqa: PLC0415

                res = accounts_api.admin_set_password(creds[0], creds[1], target,
                                                     str(new_password))
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": f"调用服务器失败：{exc}"}
            if not res.get("ok"):
                return {"ok": False, "error": str(res.get("error") or "服务器拒绝")}
            self._sync_after_server()
            self._refresh_self(target)
            return {"ok": True,
                    "message": f"账号 {target} 的密码已更新（服务器为准，所有电脑立即生效）",
                    "account": target, "source": "server",
                    "invalidated": (res.get("data") or {}).get("invalidated")}
        if target == (me or {}).get("account") and not dev:
            if old_password is None:
                return {"ok": False, "error": "改自己的密码要先提供旧密码 old_password"}
            ok, msg = store.set_password(target, new_password, old_password=str(old_password))
        else:
            ok, msg = store.set_password(
                target, new_password,
                old_password=None if dev else str(old_password or ""),
            )
        if not ok:
            return {"ok": False, "error": msg}
        self._refresh_self(target)
        return {"ok": True, "message": f"账号 {target} 的密码已更新", "account": target}

    def user_set_nickname(self, nickname: str) -> dict:
        me = self._me()
        if not me:
            return {"ok": False, "error": "还没有登录（请先在登录窗口用账号密码登录）"}
        ok, msg = self._user_store().set_nickname(me["account"], str(nickname or "").strip())
        if not ok:
            return {"ok": False, "error": msg}
        self._refresh_self(me["account"])
        return {"ok": True, "message": msg, "account": me["account"],
                "nickname": str(nickname).strip()}

    def user_set_avatar(self, path: str) -> dict:
        me = self._me()
        if not me:
            return {"ok": False, "error": "还没有登录（请先在登录窗口用账号密码登录）"}
        ok, msg = self._user_store().set_avatar(me["account"], path)
        if not ok:
            return {"ok": False, "error": msg}
        self._refresh_self(me["account"])
        return {"ok": True, "message": msg, "account": me["account"]}

    def user_login_history(self, account: str = "") -> dict:
        me = self._me()
        if not me:
            return {"ok": False, "error": "还没有登录（请先在登录窗口用账号密码登录）"}
        target = str(account or me["account"]).strip()
        if target != me["account"] and not self._is_dev():
            return {"ok": False, "error": users_mod.permission_error("查看别人的登录历史")}
        state = self._net_state()
        if state == "offline":
            return self._offline_error("查看登录记录")
        if state == "online" and self._is_dev():
            creds = self._online_admin()
            if creds is not None:
                try:
                    from douyin_auto import accounts_api  # noqa: PLC0415

                    res = accounts_api.admin_sessions(creds[0], creds[1])
                except Exception as exc:  # noqa: BLE001
                    res = {"ok": False, "error": str(exc)}
                if res.get("ok"):
                    sessions = [s for s in (res.get("sessions") or [])
                                if str(s.get("account") or "") == target]
                    hist = [str(s.get("issued_at") or "") for s in sessions if s.get("issued_at")]
                    return {
                        "ok": True,
                        "account": target,
                        "nickname": (sessions[0].get("nickname") if sessions else ""),
                        "count": len(sessions),
                        "history": hist,
                        "sessions": sessions,
                        "source": "server",
                        "message": f"账号 {target} 在服务器上共有 {len(sessions)} 条登录记录（含设备/主机/IP）",
                    }
        store = self._user_store()
        user = store.get(target)
        if user is None:
            return {"ok": False, "error": f"没有这个账号：{target}"}
        hist = list(user.get("login_history") or [])
        return {
            "ok": True,
            "account": target,
            "nickname": user.get("nickname"),
            "count": len(hist),
            "last_login": user.get("last_login"),
            "login_count": user.get("login_count"),
            "history": hist,
            "message": f"账号 {target} 最近 {len(hist)} 次登录："
                       + ("、".join(hist[-5:]) if hist else "（还没有登录记录）"),
        }

    def user_kick(self, account: str) -> dict:
        """★ v1.0.27：**强制下线**（服务器让该账号所有 token 立刻失效）。"""
        me = self._me()
        if not me or not self._is_dev():
            return {"ok": False, "error": users_mod.permission_error("把账号踢下线")}
        target = str(account or "").strip()
        if not target:
            return {"ok": False, "error": "要踢哪个账号？"}
        state = self._net_state()
        if state == "offline":
            return self._offline_error("强制下线")
        if state != "online":
            return {"ok": False, "error": "没有在线会话，强制下线需要联网"}
        creds = self._online_admin()
        if creds is None:
            return {"ok": False, "error": "拿不到管理员凭据，无法调用服务器"}
        try:
            from douyin_auto import accounts_api  # noqa: PLC0415

            res = accounts_api.admin_kick(creds[0], creds[1], target)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"调用服务器失败：{exc}"}
        if not res.get("ok"):
            return {"ok": False, "error": str(res.get("error") or "服务器拒绝")}
        self._sync_after_server()
        return {"ok": True,
                "message": str((res.get("data") or {}).get("message") or "已踢下线"),
                "account": target, "kicked": (res.get("data") or {}).get("kicked"),
                "source": "server"}

    def call(self, name: str, args: dict) -> dict:
        args = args or {}
        if name == "schedule":
            return self.schedule(
                action=str(args.get("action") or "list"),
                name=str(args.get("name") or ""),
                preset=str(args.get("preset") or ""),
                start=str(args.get("start") or ""),
                stop=str(args.get("stop") or ""),
                days=args.get("days"),
                enabled=bool(args.get("enabled", True)),
                autostart_on_boot=bool(args.get("autostart_on_boot")),
            )
        if name == "presets":
            return self.presets(
                action=str(args.get("action") or "list"),
                name=str(args.get("name") or ""),
                accounts=str(args.get("accounts") or "all"),
                targets=str(args.get("targets") or "all"),
                actions=args.get("actions"),
                count=int(args.get("count") or 1),
                mode=str(args.get("mode") or "sequential"),
                max_parallel=int(args.get("max_parallel") or 3),
                browse=bool(args.get("browse")),
                stay_seconds=int(args.get("stay_seconds") or 30),
            )
        if name == "trash":
            return self.trash(str(args.get("action") or "list"), str(args.get("which") or ""))
        if name == "dashboard":
            return self.dashboard(str(args.get("day") or ""))
        if name == "check_update":
            return self.check_update(bool(args.get("apply")))
        if name == "list_accounts":
            return self.list_accounts()
        if name == "list_targets":
            return self.list_targets()
        if name == "list_questions":
            return self.list_questions()
        if name == "add_question":
            idx = args.get("index")
            return self.add_question(str(args.get("text") or ""), int(idx) if idx else None)
        if name == "update_question":
            return self.update_question(str(args.get("which") or ""), str(args.get("text") or ""))
        if name == "delete_question":
            return self.delete_question(str(args.get("which") or args.get("text") or ""))
        if name == "add_target":
            return self.add_target(args.get("query") or args.get("target") or "", quick=bool(args.get("quick")))
        if name == "delete_target":
            return self.delete_target(str(args.get("target") or args.get("key") or ""))
        if name == "pin_target":
            return self.pin_target(
                args.get("target") or args.get("key") or "",
                pinned=bool(args.get("pinned", True)),
            )
        if name == "add_account":
            return self.add_account()
        if name == "delete_account":
            return self.delete_account(str(args.get("account") or args.get("account_id") or ""))
        if name == "identify_account":
            return self.identify_account(str(args.get("account") or ""))
        if name == "login_account":
            return self.login_account(
                str(args.get("account") or args.get("accounts") or args.get("account_id") or "")
            )
        if name == "account_flag":
            return self.account_flag(
                account=str(args.get("account") or args.get("accounts") or ""),
                action=str(args.get("action") or "list"),
                reason=str(args.get("reason") or ""),
                flag=str(args.get("flag") or "search_blocked"),
            )
        if name == "browse":
            return self.browse(
                where=str(args.get("where") or "following"),
                accounts=args.get("accounts", "all"),
                seconds=int(args.get("seconds") or 60),
                scroll=bool(args.get("scroll", True)),
                mode=str(args.get("mode") or "sequential"),
                max_parallel=int(args.get("max_parallel") or 3),
                finish=bool(args.get("finish", True)),
                force=bool(args.get("force")),
                order=str(args.get("order") or "account"),
            )
        if name == "get_console":
            return self.get_console()
        if name == "read_logs":
            return self.read_logs(int(args.get("lines") or 60))
        if name == "update_settings":
            return self.update_settings(args.get("changes") or {})
        if name == "run_task":
            return self.run_task(
                target=args.get("target", ""),
                actions=args.get("actions") or [],
                accounts=args.get("accounts", "all"),
                count=int(args.get("count") or 5),
                dry_run=bool(args.get("dry_run")),
                mode=str(args.get("mode") or "sequential"),
                max_parallel=int(args.get("max_parallel") or 3),
                force=bool(args.get("force")),
                order=str(args.get("order") or "account"),
                # ★ v1.0.9："只盯新作品（最近 N 小时）"循环监测（kind="new_works"）
                kind=str(args.get("kind") or args.get("mode_kind") or ""),
            )
        if name == "task_status":
            return self.task_status()
        if name == "stop_task":
            return self.stop_task(str(args.get("account") or args.get("account_id") or ""))
        if name == "auto_all":
            return self.auto_all(
                count=int(args.get("count") or 0),
                mode=str(args.get("mode") or "sequential"),
                max_parallel=int(args.get("max_parallel") or 3),
                dry_run=bool(args.get("dry_run")),
                actions=args.get("actions"),
            )
        if name == "rename_account":
            return self.rename_account(
                account=str(args.get("account") or args.get("account_id") or ""),
                nickname=str(args.get("nickname") or args.get("name") or ""),
            )
        if name == "monitor":
            return self.monitor_task(
                action=str(args.get("action") or "status"),
                account=str(args.get("account") or args.get("accounts") or ""),
                target=str(args.get("target") or ""),
                browse_minutes=float(args.get("browse_minutes") or 3),
                browse_max_minutes=float(args.get("browse_max_minutes") or 0),
                lobby_minutes=float(args.get("lobby_minutes") or 2),
                lobby_max_minutes=float(args.get("lobby_max_minutes") or 0),
                check_interval_minutes=float(args.get("check_interval_minutes") or 30),
                browse_limit=args.get("browse_limit"),
                stop_mode=str(args.get("stop_mode") or "manual"),
                duration_minutes=float(args.get("duration_minutes") or 0),
                actions=args.get("actions"),
            )
        if name == "user_whoami":
            return self.user_whoami()
        if name == "user_list":
            return self.user_list()
        if name == "user_add":
            return self.user_add(
                account=str(args.get("account") or ""),
                password=str(args.get("password") or ""),
                nickname=str(args.get("nickname") or ""),
                level=str(args.get("level") or "member"),
            )
        if name == "user_update":
            return self.user_update(
                account=str(args.get("account") or ""),
                nickname=(str(args.get("nickname")) if args.get("nickname") is not None else None),
                level=(str(args.get("level")) if args.get("level") is not None else None),
            )
        if name == "user_delete":
            return self.user_delete(str(args.get("account") or ""))
        if name == "user_set_password":
            old = args.get("old_password")
            return self.user_set_password(
                account=str(args.get("account") or ""),
                new_password=str(args.get("new_password") or args.get("password") or ""),
                old_password=(str(old) if old is not None else None),
            )
        if name == "user_set_nickname":
            return self.user_set_nickname(str(args.get("nickname") or args.get("name") or ""))
        if name == "user_set_avatar":
            return self.user_set_avatar(str(args.get("path") or ""))
        if name == "user_login_history":
            return self.user_login_history(str(args.get("account") or ""))
        if name == "user_kick":
            return self.user_kick(str(args.get("account") or ""))
        return {"ok": False, "error": f"没有这个工具：{name}"}
