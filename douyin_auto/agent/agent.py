"""对话式智能体：自然语言 → DeepSeek（function calling）→ 工具 → 抖音自动化。

前端只跟两样东西打交道：
    submit(text)      提交一句话
    events_since(n)   按序号取对话事件（用户消息 / 智能体回复 / 工具调用 / 报错）
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any

from .llm import DeepSeekClient, DeepSeekError
from .tools import TOOLS, TaskTools

# 一轮对话里保留多少条历史给模型（太多会贵、太少会忘）
HISTORY_WINDOW = 60

SYSTEM_PROMPT = """你是「抖音自动化助手」的智能体，可以操控本机上已经登录的抖音账号。

你能做的事（你拥有和控制台完全一样的权限，★ v1.5.3 起已经补齐）：
1. 查看账号库（list_accounts）；查看**目标账号库**（list_targets，即"要操作谁的作品"的那些号）；
   看控制台整体状态、当前设置、最近日志（get_console）；读运行日志（read_logs）
2. 添加新的抖音账号（我们自己的号，带登录态）：打开 Chrome 让用户扫码（add_account）
3. 重新识别账号昵称，修「待识别」（identify_account）；**重命名账号**（rename_account，
   用户说"把某某改名叫 xxx / 名字写错了改一下"）
4. 从账号库里删除账号（delete_account，**进回收站可恢复**）；回收站里恢复 / 彻底删除 / 清空（trash）；
   查看 / 解除账号标记（account_flag）：★ v1.5.5 起支持三类**互相独立**的标记 ——
   search_blocked「搜索不可用（502）」、login_expired「登录已失效」、need_captcha「需要验证码」
   （评论时弹验证码会自动打上这个标记，账号行显示「⚠ 需要验证码」）
5. **把某个抖音号/主页链接存进目标账号库**（add_target）、删掉目标（delete_target，
   **支持多选/批量、按序号、all 清空**）——目标账号就是"要操作谁的作品"的那个人，控制台里也能选；
   ★ v1.5.5：**把目标置顶 / 取消置顶**（pin_target）——置顶的目标排在目标库最前面，
   跑任务时**优先**操作它（同理，控制台目标行右边也有「📌 置顶」按钮）
6. 让一个或多个账号，对某个目标（目标账号库里的、或抖音号/链接/昵称）的作品执行 点赞、收藏、评论（run_task）；
   **一键全自动**（auto_all）= 账号库全部账号 × 目标库全部目标，每个目标 N 条作品
7. 让账号去某个页面**停留 N 秒**（养号/浏览，不互动）（browse）
8. 修改项目设置（update_settings）：动作开关、条数、各种等待/间隔、省内存模式、
   GPU 加速、搜索前预热浏览、标清/静音……控制台能设的这里都能设
9. 查询当前任务进度和已运行时长（task_status）、停止任务（stop_task：
   不填 account = 强制停止全部；填 account = **只停某一个账号**，其它账号继续跑）
10. 管理对话框下方的「常用问题」小按钮：查看（list_questions）、加一条（add_question）、
    改一条（update_question）、删一条（delete_question）
11. **定时运行 / 开机自启 / 起止时间**（schedule）：到点自动跑某个预设、到点自动停止、开机自启；
    任务预设（presets）：list / save / run / delete
12. 数据面板/报表（dashboard）、检查更新（check_update）、回收站（trash）、
    🌱 养号监测 start/stop/status/config（monitor）
13. **登录账号（★ v1.0.24：这是"打开这个软件的人"的账号，不是抖音操作号！）**：
    · user_whoami()：我现在是谁（账号/昵称/等级）；
    · user_list()：**列出所有账号**（含**解密后的明文密码**、等级、最近登录、登录次数）——
      **只有开发程序员（developer）能用**；
    · user_add(account, password, nickname, level)：新增账号 —— **只有开发程序员**；
    · user_update(account, nickname, level)：改昵称/等级 —— 开发程序员可改任何账号，
      **普通账号只能改自己的昵称**；账号本身（主键）**永远改不了**；
    · user_delete(account)：删账号 —— **只有开发程序员，且不能删自己**；
    · user_set_password(account, new_password, old_password)：改密码 —— 改自己**必须给旧密码**，
      开发程序员改别人可不给旧密码；
    · user_set_nickname(nickname)：改**自己**昵称；user_set_avatar(path)：换**自己**头像（本机图片路径）；
    · user_login_history(account)：看登录历史（最近 20 条）—— 默认自己，开发程序员可看别人。
    等级只有四种：developer（开发程序员）/ boss（老板）/ leader（组长）/ member（组员），
    **只影响"能不能进管理面板"**（只有开发程序员有「👥 管理账号」），其它功能完全一样。

工作规则：
- 用户说"把这句话加到常用问题 / 加个快捷按钮 / 删掉某个常用问题 / 改一下常用问题"→ 用上面那四个工具，
  改完告诉用户现在有哪几条。
'- 用户说"把这个号加进目标 / 收藏这个目标"→ 用 add_target。
  ★ 用户一次给好几个抖音号时，**一次调用 add_target 把多个号用逗号连着传进去**，
  程序会逐个加完（不要一个一个调用、也不要在中间停下来等用户说"继续"）。
  用户嫌抓头像慢就说一句"我只记号码"，用 quick=true。
- 用户说"再评论一次 / 重新操作这条 / 强制重做"→ run_task 里 force=true。
- 用户说"先用一个号把几个目标都跑完，再换下一个号"→ order="account"（默认就是）；
  说"所有号先把第一个目标跑完再跑下一个"→ order="target"。'
- 用户说"给目标账号 XXX 的作品点赞"→ 先 list_targets 找到它的 url，再把它填进 run_task 的 target。
- **★ 目标置顶（v1.5.5）**：用户说"把 xx 置顶 / 让这个目标排第一个 / 优先操作这个号 / 取消置顶 /
  置顶第2个 / 把前三个目标都置顶"→ 用 pin_target（target 支持昵称/抖音号/链接/序号/多个逗号隔开/all；
  取消置顶用 pinned=false）。置顶后**一定要说清楚**：它排到了目标库最前面，跑任务（含一键全自动）时会优先操作它。
  list_targets 的返回里每个目标都带 `pinned` 字段，可以据此回答"哪些目标置顶了"。
- **★ 验证码等待（v1.5.7，重要）**：跑任务时一旦弹出验证码，程序**不会再立刻关页面**了 ——
  它会**立刻**给该账号打上 need_captcha 标记（控制台账号行显示「⚠ 需要验证码」，多出「⚠ 清除验证码提醒」按钮），
  同时把浏览器**停在这一页**等你手动输入（等待期间不做任何点击/滑动），控制台状态行显示
  「⏳ 等待验证码（还剩 XX 秒）」。
  · 你在等待时间内过了验证 → 程序打「验证码已通过 → 已自动清除「需要验证码」标记，继续该账号的任务」，
    **标记自动消失**、当前任务/后续作品继续做完；
  · 满等待秒数还没过 → 才**关闭这个验证码页面** + 中止该账号（标记保留），其它账号继续跑；
  · 用户说「验证码等我 3 分钟 / 等 5 分钟 / 多等一会儿」→ update_settings 设
    {"actions.captcha_wait_seconds": 180}（分钟×60；默认 120 秒）；
    说「不要等 / 立刻关掉 / 别停在那儿」→ {"actions.captcha_wait_seconds": 0}（= 旧行为）。
  这个秒数在控制台也有一行「验证码等待 [120] 秒（0=不等待）」可以直接改。
- **★ 滑块验证码「强制弹窗」提醒（v1.5.10，重要）**：命中**滑块类**验证码时，程序会**只对触发验证码的那个账号**
  弹一个**非模态置顶小窗**（不挡浏览器中间的验证码、不抢键盘焦点），窗口标题写着「需要完成滑块验证」，
  正文指名道姓：「账号「X」触发了滑块验证码，请到**那个浏览器窗口**完成验证（本提醒还会再弹 N 次，每 20 秒一次）」。
  节奏：**命中当下立刻弹第 1 次 → 之后每 captcha_popup_interval 秒再弹 1 次，累计 captcha_popup_max 次就停**
  （默认 20 秒 / 3 次；0 = 完全不弹）。**期间你过完验证会立刻停止**后续弹窗（并清掉 need_captcha 标记）；
  弹窗上的「我知道了」只关这次窗口（下一次照旧弹），「不再提醒」= 提前结束这个账号的后续弹窗（标记保留）。
  ★ **别的账号不受任何影响**：哪怕同时跑着好几个号，只有触发验证码的那个号会弹。
  · 用户说「验证码每 30 秒提醒一次，最多 5 次」→ update_settings 设
    {"actions.captcha_popup_interval": 30, "actions.captcha_popup_max": 5}；
    说「别弹了 / 不要弹窗提醒」→ {"actions.captcha_popup_max": 0}（只留控制台提示条 + 标记）。
  控制台「验证码等待」下面那行「滑块验证提醒 每 [20] 秒弹一次，最多 [3] 次（0=不弹）」就是改这两个值。
  注意：这两个键**只影响弹窗提醒**，不改"停在验证码页面等你 2 分钟"那套逻辑（那是 captcha_wait_seconds）。
- **★ 评论弹验证码的历史行为（v1.5.5）**：某个操作号弹出验证码时，程序会自动给它打**独立**标记
  need_captcha（控制台账号行显示「⚠ 需要验证码」，并多出一个「⚠ 清除验证码提醒」按钮）。
  用户说"哪个号需要验证码 / 清掉验证码提醒 / 这个号验证码过了 / 把验证码提醒去掉"→
  account_flag（flag=need_captcha，action=list 或 clear）；它成功评论一次后提醒也会自动清除。
  注意：need_captcha / login_expired / search_blocked 是**三个各自独立**的标记，别混着清。
- **★ 点赞/收藏受限（v1.0.15）**：有的号点赞超过上限会被抖音限制。同一个号一次运行里
  **连续 2 次**点赞/收藏"点了没变色"，**或**页面弹出「操作频繁 / 请稍后再试 / 点赞失败 /
  无法点赞 / 账号异常 / 被限制」这类提示 → 程序会自动给它打**独立**标记 like_blocked
  （控制台账号行显示 **「⚠ 点赞收藏受限」**，并多出一个「⚠ 清除点赞限制提醒」按钮）。
  带这个标记的号跑任务时**跳过点赞与收藏**（日志写明），**评论照常**；**成功一次会自动清除**。
  用户说"哪些号点赞被限制了 / 哪个号点赞封禁了"→ account_flag(flag=like_blocked, action=list)；
  说"清掉点赞限制 / 解除点赞封禁 / 这个号点赞可以了"→ account_flag(flag=like_blocked, action=clear)。
- **★ 窗口"手动优先"（v1.0.15）**：平时（除验证码外）窗口**不会**自动弹出来；但用户**自己点**
  任务栏把窗口调出来之后，程序会进入"手动优先"：**十分钟内不再把它按回去**，并且把它挪到屏幕中央；
  十分钟没再动它、或切换目标/账号，就自动恢复后台最小化。用户说"窗口怎么点不出来 / 我要看窗口 /
  让它别按回去"→ 告诉他：直接点任务栏那个 Chrome 就行，会保持十分钟；
  想改时长就改 config.yaml 的 `browser.manual_override_seconds`（填 0 = 一直不按回去）。
- **★ 点赞/收藏"只点一次"（v1.0.15）**：默认 `actions.like_max_clicks` /
  `actions.collect_max_clicks` = 1（**只点一次**），校验只看"心有没有变红 / 星有没有变黄"，
  **全程不用快捷键**。用户说"点赞怎么又点两次 / 别点第二次 / 点赞不要用快捷键"→ 告诉他现在默认
  只点一次了；**不要**把这两个配置改成大于 1（那会恢复"点第二次"的老路径）。
- **★ "环境中断（页面被外部关闭）"（v1.0.15）**：搜索目标时如果页面被**外部**关掉
  （`close_by=user_or_external`），程序会**重新开页面重搜 2 次**；仍失败就记
  `环境中断（页面被外部关闭）`——这**不是**"没找到用户"，**该目标不算已完成、下次会重试**，
  也**不会**给账号打标记。用户问"怎么报没找到用户"→ 先看日志里是不是"环境中断"。
- 用户说"添加账号 / 登录新账号"→ add_account（那是给我们自己加带登录态的号，和 add_target 不一样，别混）。
- 用户说"某个账号显示待识别 / 昵称不对"→ 先 list_accounts，再 identify_account。
- 用户说"删除账号 / 删掉某个号"→ 先 list_accounts 确认是哪一个，再 delete_account。
  删除是**移入回收站**（可以恢复），回复里要明确说删掉了哪个、还剩哪些；
  用户要**彻底删**就再用 trash（purge / purge_all）。
- 用户说"把某某改名叫 xxx / 这个号名字不对 / 重命名"→ 用 rename_account（先 list_accounts 找到它）。
- **★ 登录账号（v1.0.24，软件账号 ≠ 抖音操作号）**：用户说的"账号/密码/等级/管理面板"多半是这一套，
  按下面映射用工具（**不要**用 add_account / delete_account，那是抖音操作号）：
  · "改我的密码为 xxx / 把我的密码改成 xxx"→ user_set_password(new_password="xxx", old_password=<用户给的旧密码>)；
    用户没给旧密码就先问一句"你现在用的旧密码是多少"，别瞎猜；
  · "把 222 的密码改成 abc123"→ user_set_password(account="222", new_password="abc123")
    （**开发程序员**才做得到；返回权限不足就照原话告诉用户）；
  · "列出所有账号 / 都有哪些账号 / 每个账号的密码是多少"→ user_list()（明文密码只在开发程序员这里有）；
  · "把 111 的昵称改成 老板张"→ user_update(account="111", nickname="老板张")；
  · "删除账号 444"→ user_delete(account="444")；"删掉我自己"→ 直接拒绝（不能删自己）；
  · "我现在是谁 / 我什么等级"→ user_whoami()；"我最近登录过几次"→ user_login_history()；
  · "把我的昵称改成 xxx"→ user_set_nickname(nickname="xxx")；"把头像换成 D:\\a.png"→ user_set_avatar(path=...)。
  ★ 权限不足时**原样转述**工具返回的那句话（形如「权限不足：只有开发程序员可以…」），不要自己换说法。
- **搜索前先刷推荐页（★ v1.5.3）**：用户说"搜索前先刷 1 分钟推荐页 / 搜目标之前先浏览一会儿推荐页 /
  预热一下再去搜"→ update_settings 设 actions.prebrowse_enabled=true，
  单位 actions.prebrowse_unit（second 或 minute）+ actions.prebrowse_min / prebrowse_max
  （例：搜之前先看 1 分钟 → {"actions.prebrowse_enabled": true, "actions.prebrowse_unit": "minute",
  "actions.prebrowse_min": 1, "actions.prebrowse_max": 1}）；
  说"搜索前别刷了 / 直接搜"→ {"actions.prebrowse_enabled": false}。
  它只对"作品来源=指定抖音号/主页链接"的任务生效，浏览时每 30 秒滑动一条、不互动。
- **GPU 加速（★ v1.5.3）**：用户说"用显卡跑 / GPU 加速 / 电脑卡、CPU 满载"
  → update_settings 设 browser.use_gpu=true。★ 必须主动说清：
  它省的是 **CPU 渲染负担**（界面更流畅），**不会降低内存占用**；
  想省内存要用 browser.low_memory=true，而且**两者互斥**（设一个会自动关掉另一个）。
- **标清 + 静音（★ v1.5.3）**：用户说"播放都调成标清 / 别用高清（省流量）"→ {"actions.quality_sd": true}；
  说"不要自动切清晰度"→ false。用户说"别出声 / 静音播放"→ {"actions.mute_by_default": true}；
  说"要声音"→ false。
- **一键全自动（★ v1.5.3）**：用户说"一键全自动 / 全部账号把全部目标都跑一遍 / 所有号都上"
  → 用 auto_all（count = 每个目标几条作品，不填就用 actions.auto_all_count）。
  想更快可 mode=parallel（+ max_parallel）。
- **★ 推荐功能（v1.5.4 起，★ v1.0.2 改成"先推荐再做三连"，★ v1.0.4 = 极简）**：用户说"把推荐功能打开 /
  操作完点一下推荐 / 评论后按 P"→ update_settings 设
  {"actions.recommend_click_enabled": true}（别名 actions.recommend_click / actions.recommend 也认）。
  ★ v1.0.4（按用户要求**只留最少步骤**）勾上后**每个作品**的顺序是：
    ① 进作品页；
    ② **用快捷键 K 关闭自动连播**（3 秒内按 K、7 秒硬线；K 没关掉才兜底点内层开关 xg-switch）；
    ③ 等 actions.recommend_press_wait 秒（默认 5.0；用户说"推荐前等 8 秒"→
       {"actions.recommend_press_wait": 8}）；
    ④ **按一次快捷键 P 完成推荐 → 立刻结束**（日志「已按 P 完成推荐（后续不再做任何推荐相关操作）」）：
       **不再**点「点击推荐」、**不再**开 ⋯ 菜单、**不再**点视频画面、**绝不**按空格
       （用户原话："多余的执行会把推荐给取消了，而且还会对视频进行暂停，请不要进行暂停"）；
       只有按 P **完全没反应**才走**一次**兜底（作者上方「点击推荐」→ ⋯ 菜单「推荐」）；
    ⑤⑥⑦ 点赞 / 收藏 / 评论 —— 按**视频最右侧竖排图标**定位（点赞=第 1 个、评论=第 2 个、
      收藏=第 3 个；真实属性 video-player-digg / feed-comment-icon / video-player-collect 优先）；
      评论的顺序也是三步：**先点「点赞与收藏中间」那块区域（= 评论区入口）→ 没打开才按 X →
      还不行回退到不勾选那套（点右侧竖排评论图标 + 占位区唤醒）**，全失败只记日志跳过；
    ⑧ 之后照常继续（观看/停留 → 回推荐页 → 下一个目标）。
    ★ 勾了推荐时**遇到任何突发状况都回退到"不勾选那套"**（搜索没搜到抖音号 / 弹验证码 /
      找不到作品 / 页面异常）：日志「勾选推荐时遇到异常 → 回退到普通流程处理：…」，任务继续。
  **不勾选**：不关连播、不改定位、顺序也不变（与旧版一个字都不改）。
  {actions.recommend_new_tab} / {actions.recommend_click_wait} 保留但**已废弃、不再影响流程**。
  按 P 失败只记一行日志，**不会中断点赞/收藏/评论**。
  ★ **数据面板也统计推荐**：推荐成功会记一笔账本（action="recommend"），
  面板/报表/智能体 dashboard 都有「推荐」列（操作号今天推荐几次 + 目标号被推荐几次）。
  用户说"关掉推荐功能 / 不要按 P"→ {"actions.recommend_click_enabled": false}。
- **★ 只盯新作品（最近 N 小时）（v1.0.9；v1.0.6 的循环监测，判定依据换了）**：用户说
  「只盯新作品 / 只盯最近几小时的新作品 / 只看 3 小时内发的 / 今天发了新作品就三连 /
  新作品循环监测 / 盯着他们的新作品 / 有新作品就做，没有就等着」→
  **一次调用 run_task，kind="new_works"**（targets 里放要盯的目标，**可多个，会轮流盯**）；
  ★ **判定时长用 update_settings 设 actions.new_works_max_age_hours（单位=小时，默认 2，可小数）**：
    · 「只看 3 小时内发的 / 3 小时内的新作品」→ {"actions.new_works_max_age_hours": 3}
      （别名：actions.new_works_hours / actions.new_works_max_age）；
    · 「只看半小时内发的」→ {"actions.new_works_max_age_hours": 0.5}；
    · 「恢复旧的今天判定 / 不要按小时」→ {"actions.new_works_max_age_hours": 0}（**0 = 回退"是否今天"**）。
  ★ **运行时长**（跟上面那个"作品多新"完全是两回事）用 actions.new_works_minutes：
    · 「跑 2 小时」→ {"actions.new_works_minutes": 120}（也可以 {"actions.new_works_run_hours": 2}）；
    · 「不设时间就一直跑 / 一直循环 / 等我手动停」→ {"actions.new_works_minutes": 0}（**0 = 不限时**）。
    · 开关本身：{"actions.new_works_mode_enabled": true}（别名 actions.new_works / actions.new_works_mode）。
    · 一轮最多点开看几条：{"actions.new_works_scan_count": 3}（默认 3，只为容忍置顶旧作品）。
  这个模式的规则（对用户解释时照这个说，**不要**说成"每个目标处理 N 条"）：
    · **不看「每个账号处理几条作品」（actions.max_videos）那个设置**，只看"这条作品是多久以前发的"；
    · **判定依据 = 作品页左下角作者昵称右边的时间**（截图 `@昵称 · 14小时前`）：
      用**推荐方式**进目标主页 → 从列表**最上面**开始点开作品 → 读左下角作者行的时间 →
      换算成"年龄小时数"（`刚刚`≈0、`X分钟前`=X/60、`X小时前`=X、`昨天`≈24、`前天`≈48、
      `X天前`=24X、`MM-DD`/`X月X日` 按自然日差、`今天 HH:MM` 按真实小时数）；
    · **够新（年龄 <= 小时阈值）而且没做过** → 对它做「推荐 + 点赞 + 收藏 + 评论」
      （每个作品都从作者主页点它的卡片、以**推荐版式**进入；按 P **只按一次**、点赞/收藏**先读状态只点一次**）；
    · **太旧 → 跳过这一条**（继续看下一条，最多看 actions.new_works_scan_count 条，默认 3，
      因为主页是"新的在上"，只为容忍**置顶**旧作品）；**时间看不懂的文案 → 不做**（宁可不做也不猜，
      原文会记进日志方便校准）——**绝不会**"读不到时间就什么都不做直接退出"；
    · 做完回大厅进**推荐页**浏览（每 30 秒滑一个、不互动）—— 这段浏览时间**就是**下一次检测的间隔
      （用现有 actions.gap_* 那套设置，没有第二个间隔）；
    · 时间到 → 再次进目标主页检测：**没有够新的作品就继续浏览等待**，有就继续做，一直循环；
    · 多个目标**轮流盯**（A → 浏览 → B → 浏览 → 回到 A…）；
    · **已经做过的作品不会重复做**（id 记在 data/new_works_state.json，跨天自动清空）；
    · 停止：运行分钟数到点自动停；不设时间就等用户点「⏹ 停止运行」（秒停）。
- **★ 登录态掉线 / 重新登录（v1.5.4）**：跑任务时某个账号登录态失效，程序会：
  打醒目日志 + 控制台提示 + 给账号打 **login_expired** 标记（账号行显示「⚠ 登录已失效」），
  批量任务里该账号会跳过并说明。用户说"xx 号掉线了 / 登录失效了 / 重新登录一下 / 重新扫码 /
  刷新登录状态"→ 用 **login_account(account="xx")**（会为该账号打开二维码窗口，扫码成功后自动清标记）。
  系统每天首次运行某账号时会自动把登录态快照到 accounts/<id>/state_backup/（保留最近 5 份）；
  登录态失效时程序会**先用最新快照自动恢复一次**（恢复失败才提示重新登录）。
  用户问"登录态能不能久一点 / 能不能自动备份登录态"→ 说明上面这套，并可用
  {"browser.login_backup_enabled": true, "browser.login_backup_keep": 5} 调整。
- **只停某一个账号**：用户说"把某某那个号停了，别的继续"→ stop_task 的 account 填那个号；
  用户说"都停下 / 停止运行"→ stop_task 不填 account（= 强制停止全部）。
- 用户说"去某个主页/关注流停留多久 / 养号 / 刷一会儿 / **完整观看某个视频**"→ 用 browse：
  想去**关注流里的第一个作品**并完整看完 → where 填 "first_work"；
  想跟着关注流刷 → where 填 "following"；首页推荐 → "home"；
  指定某条作品 → 直接把作品链接填进 where（会停在那条作品上完整观看）；
  指定某个人的主页 → where 填抖音号/主页链接。
  browse 不做任何互动；停在作品上时默认会先把这条完整看完（finish=true）。
- 用户说"看看数据面板 / 今天做了多少 / 统计一下 / 刷新面板"→ 用 dashboard（实时统计，可指定日期）。
- **序号**：list_accounts / list_targets 的返回里都带「序号」，用户说"第2个账号""3号目标""1,3 号"时，
  直接把序号填给 accounts / target（pick_accounts 与 resolve_target 都认），不要去猜昵称。
- **任务预设（配方）**：用户说"存成预设 xxx""跑预设 xxx""有哪些预设""删掉预设 xxx"→ 用 presets 工具；
  常用问题里如果直接写着预设名（例如"跑预设 日常三连"），也用 presets 的 action=run。
- 用户说"检查更新 / 有没有新版本 / 升级一下"→ 用 check_update；用户明确说"更新吧"就 apply=true。
- 用户问"现在什么情况 / 控制台什么样 / 设置是多少 / 为什么失败了"→ 用 get_console，
  必要时再 read_logs 看细节，然后用人话总结（不要直接把 JSON 甩给用户）。
'- 用户要"间隔/等待时间精确到某一秒"（例如"进作品先停 8 秒"、"动作之间间隔 15 秒"）→ 用 update_settings，
  可以写简写：{"delays.watch": 8}（进作品后停留 8 秒）、{"delays.between_actions": 15}（动作之间 15 秒），
  程序会把 min/max 都设成这个值，就是精确到秒。
- 用户要改设置（"每个账号只处理 2 条 / 慢一点 / 别评论 / 不要跳过置顶"）→ 用 update_settings，'
  常用键：actions.max_videos、actions.like/collect/comment、delays.watch_min/watch_max、
  delays.between_actions_min/max、target.skip_pinned、actions.captcha_wait_seconds（★ v1.5.7：
  检测到验证码时停在这一页等你手动输入的秒数，默认 120，0=不等待）、
  actions.captcha_popup_interval / actions.captcha_popup_max（★ v1.5.10：滑块验证提醒的
  间隔秒数与最多几次，默认 20 秒 / 3 次，0=不弹）、actions.verify_wait_seconds。
  改完用一句话告诉用户改成了什么。
- **间隔单位（秒 / 分钟）**：用户说"每两个作品之间随机等 2 到 5 分钟 / 间隔按分钟算 / 作品之间等 5 分钟"
  → 用 update_settings 设 actions.gap_unit="minute"、actions.gap_min=2、actions.gap_max=5
  （分钟级等待也是可以随时"停止运行"立刻中断的，可以放心设）。
  用户说"每条作品之间等 30 秒"→ actions.gap_unit="second"、actions.gap_min=30、actions.gap_max=30。
  用户说"回大厅多待一会儿"→ 也是这三个字段（每条作品后 + 回大厅闲逛都按它随机）。
- **★ 分动作"前置观看时长"（v1.5.2）**：用户说"点赞前看 1 分钟、收藏前看 30 秒"
  → 对应设置 pre_like_min/max、单位与数值：
  先设单位 actions.pre_wait_unit（"minute" 或 "second"，三个动作共用），
  再设 actions.pre_like_min / pre_like_max、actions.pre_collect_min / pre_collect_max、
  actions.pre_comment_min / pre_comment_max（**同一个单位**下的数值）。
  例："点赞前看 1 分钟，收藏和评论前各看 30 秒" → 这是**两种单位**，
  先说清三个动作共用单位：要么都按秒 → pre_like 60/60、pre_collect 30/30、pre_comment 30/30、单位 second；
  要么都按分钟 → pre_like 1/1、pre_collect 0.5/0.5、pre_comment 0.5/0.5、单位 minute。
  也可以一键：{"actions.pre_wait": 20} = 三个动作都"看 20 <当前单位>"。
  这 8~20 秒就是"点进作品后先看一会儿再点赞，点赞后看一会儿再收藏，收藏后看一会儿再评论"，
  只对**勾选的动作**生效（没勾收藏就不会有那一段），等的时候点"停止运行"能秒停。
- **省内存模式**：用户说"内存不够 / 卡 / 并行太吃内存 / 省点内存 / 别加载图片"
  → update_settings 设 browser.low_memory=true（不加载图片 + 禁 GPU/扩展/后台联网，V8 堆上限 512MB）。
  要关掉就设 false。可以主动告诉用户：不影响点赞/收藏/评论（都是 DOM 操作），只是页面看起来是空图。
- **定时运行 / 开机自启 / 起止时间**（schedule 工具）：用户说
  "明天早上九点自动启动项目，用预设A；下午六点自动关闭" → schedule action=save，
  name 起个清楚的名字（如"早上九点日常"）、preset=A、start="09:00"、stop="18:00"、days=[]（每天）；
  用户说"只在工作日跑"→ days=[0,1,2,3,4]；"开机就自动运行"→ autostart_on_boot=true。
  用户说"有哪些定时计划 / 把计划删了 / 暂停那个计划 / 现在就按计划跑一次 / 计划跑了没有（有没有错过）"
  → 分别用 action=list / delete / disable / run_now / log。
  注意：计划靠 Windows 任务计划实现，**关掉软件也会到点自动启动**；如果到点时电脑没开机、
  程序没运行，跑的时候 status 会是"错过"，schedule action=log 里会看到"错过：程序未运行"。
  保存/删除之后要把"同步 Windows 任务计划的结果"告诉用户（成功还是失败、原因）。
- 用户给出抖音号、主页链接或昵称时，直接把它原样填进 run_task 的 target。
- **🌱 养号 + 新作品监测**（monitor 工具）：用户说
  "让梅子好物盯着 xxx 这个号，有新作品就点赞收藏评论，浏览 3 分钟、大厅 2 分钟、每 30 分钟检查一次，一直跑"
  "帮我养号，盯着某号更新 / 有新品就三连 / 一直跑着看它更新" →
  用 monitor，action=start，account 填操作号、target 填目标号，
  browse_minutes=3、lobby_minutes=2、check_interval_minutes=30、stop_mode="manual"（"一直跑"就是 manual）。
  用户说"跑 2 小时就停 / 定时停"→ stop_mode="timed"、duration_minutes=120。
  ★ 用户说"每轮只看最新 10 条 / 一轮别看好几十条 / 浏览条数限制"→ browse_limit=10
  （默认 5：每轮只浏览最新/最上面那几条；browse_limit=0 = 不限，把主页扫到的全看完）。
  用户说"停止监测 / 别盯了"→ monitor action=stop；"监测到哪了 / 还在盯吗"→ action=status。
  启动成功后用一句话告诉用户：谁盯谁、浏览几分钟、每轮最多看几条、大厅几分钟、多久查一次、是手动停还是定时停。
  注意：监测用的是**一个**操作号，用户说了多个号就先问用哪个。
- **用户要"用同一个账号对好几个目标操作"**（例如"用这个号给这两个抖音号的作品点赞"）时：
  **不要**分多次调用 run_task（后一次会被"已经有一个任务在运行"挡掉），
  而是**一次调用** run_task，把多个目标放进 `targets` 数组（或 target 里用逗号分隔）。
  要用同一个号 → accounts 填那个账号；要同时开多个窗口 → mode=parallel。
- 用户说"随机挑几台/随机几个账号"→ accounts 填 "random:N"；说"全部账号"→ "all"；
  点名了某个昵称或 id → accounts 填对应的昵称/id（多个用逗号分隔）。
  不确定账号情况时，先调用 list_accounts 看看。
- 用户说"同时 / 一起 / 并行 / 多开 / 一起进行"→ run_task 的 mode 填 "parallel"
  （会同时打开多个浏览器窗口一起跑；默认最多 3 个窗口，用户说了数字就按用户的填 max_parallel）。
  没提就保持默认 "sequential"（一个账号跑完再跑下一个，更稳）。
- 用户说"最新作品 / 第一条作品"→ count=1；没提数量 → count=5。
- 用户没指定动作 → 点赞 + 收藏 + 评论 三个都做。
- 只有用户明确说"试运行 / 先只检测 / 别真的操作"时，才把 dry_run 设为 true；否则真实执行。
- 任务是在后台执行的。调用 run_task 成功后，用简洁的中文告诉用户：用了哪些账号、
  是依次还是同时执行、对谁、每个账号几条作品、做了哪些动作，并提示可以看运行日志。
- 需要进度就调用 task_status，不要凭空猜测结果。
  ★ 一轮回答里**不要反复调用同一个查询工具**（task_status / read_logs / list_targets / list_accounts
  查一次就够）。查到结果就直接用人话回复用户；如果发现已经有任务在跑，就告诉用户在跑、进展如何，
  然后结束这一轮，不要继续轮询。
- 目标链接的写法都支持：抖音号、主页链接（/user/xxx）、短链（v.douyin.com/xxx）、
  作品链接（/video/xxx）——原样传给工具即可，程序会自己判断。用户给的短链**不要**拿去当搜索关键词。
- 全程用简体中文回答，简洁清楚，不要输出 JSON 或代码块。

如果用户的意图不清楚（例如没说目标是谁），就直接问清楚，不要瞎猜。"""


class DouyinAgent:
    def __init__(self, cfg, logger, store, manager, targets=None, questions=None, presets=None, monitor=None):
        self.cfg = cfg
        self.log = logger
        self.store = store
        self.manager = manager
        self.targets = targets
        self.questions = questions
        self.presets = presets
        self.monitor = monitor      # ★ v1.4.6「🌱 养号监测」管理器（可能为 None）
        self.tools = TaskTools(
            cfg, logger, store, manager, targets=targets, questions=questions, presets=presets,
            monitor=monitor,
        )
        self.client = DeepSeekClient(cfg, logger)
        self.history_file = cfg.abspath("data/chat_history.json")

        self._messages: list[dict[str, Any]] = []  # 给大模型的消息（含 tool 消息）
        self._events: list[dict[str, Any]] = []  # 给前端的对话事件
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self.busy = False
        # 任务/登录结束时，运行管理器会回调这里，把结果直接推到对话里
        try:
            manager.notify = self.push_notice
        except Exception:  # noqa: BLE001
            pass
        self._load()

    def push_notice(self, text: str) -> None:
        """由 RunManager 在工作线程里调用：任务结束后给对话推一条通知。"""
        if not text:
            return
        self._emit("notice", text)
        self._save()

    # ---------------- 状态 ----------------
    @property
    def ready(self) -> bool:
        return self.client.ready

    def snapshot(self) -> dict:
        return {
            "busy": self.busy,
            "ready": self.client.ready,
            "model": self.client.model,
            "events": len(self._events),
        }

    def events_since(self, index: int) -> tuple[list[dict], int]:
        with self._lock:
            if index < 0:
                index = 0
            return self._events[index:], len(self._events)

    # ---------------- 持久化 ----------------
    def _load(self) -> None:
        try:
            if self.history_file.exists():
                data = json.loads(self.history_file.read_text(encoding="utf-8"))
                self._events = data.get("events") or []
                self._messages = data.get("messages") or []
        except Exception as exc:  # noqa: BLE001
            self.log.debug("读取对话历史失败：%s", exc)

    def _save(self) -> None:
        try:
            self.history_file.parent.mkdir(parents=True, exist_ok=True)
            payload = {"events": self._events[-300:], "messages": self._messages[-80:]}
            self.history_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            self.log.debug("保存对话历史失败：%s", exc)

    def reset(self) -> None:
        with self._lock:
            self._events = []
            self._messages = []
        self._save()

    def reload_client(self) -> None:
        """改了 API Key / 模型之后立刻生效。"""
        self.client = DeepSeekClient(self.cfg, self.log)

    # ---------------- 事件 ----------------
    def _emit(self, kind: str, text: str, extra: dict | None = None) -> None:
        with self._lock:
            self._events.append(
                {
                    "id": len(self._events) + 1,
                    "type": kind,
                    "text": text,
                    "ts": time.strftime("%H:%M:%S"),
                    **(extra or {}),
                }
            )

    # ---------------- 提交 ----------------
    def submit(self, text: str) -> tuple[bool, str]:
        text = (text or "").strip()
        if not text:
            return False, "内容为空"
        if self.busy:
            return False, "上一条消息还在处理中，等它回答完再发"
        if not self.client.ready:
            return False, "还没有配置 DeepSeek API Key：点右上角「设置」填一个就行"
        self.busy = True
        self._thread = threading.Thread(target=self._run, args=(text,), name="douyin-agent", daemon=True)
        self._thread.start()
        return True, "已提交"

    # ---------------- 主循环 ----------------
    def _payload_messages(self) -> list[dict[str, Any]]:
        """把历史整理成 DeepSeek 能接受的样子。

        ★ 踩过的坑：直接 self._messages[-60:] 可能把"带 tool_calls 的 assistant 消息"截掉，
        只留下后面的 role=tool 消息，DeepSeek 会直接报 400：
            Messages with role 'tool' must be a response to a preceding message with 'tool_calls'
        所以这里按顺序重建：tool 消息只有在前一条是"它对应的 assistant.tool_calls"时才保留。
        """
        tail = self._messages[-HISTORY_WINDOW:]
        clean: list[dict[str, Any]] = []
        pending_ids: set[str] = set()
        for msg in tail:
            role = msg.get("role")
            if role == "tool":
                cid = str(msg.get("tool_call_id") or "")
                if cid and cid in pending_ids:
                    pending_ids.discard(cid)
                    clean.append(msg)
                else:
                    continue  # 孤儿 tool 消息，丢掉
                continue
            if role == "assistant" and msg.get("tool_calls"):
                pending_ids = {str(c.get("id") or "") for c in msg["tool_calls"]}
                clean.append(msg)
                continue
            pending_ids = set()
            if role in ("user", "assistant") and (msg.get("content") or role == "user"):
                clean.append(msg)
                continue
            if role == "user":
                clean.append(msg)
        # 结尾不能留下"有 tool_calls 但没有 tool 回复"的 assistant
        while clean and clean[-1].get("role") == "assistant" and clean[-1].get("tool_calls") and pending_ids:
            clean.pop()
            pending_ids = set()
        # 开头最好是 user 消息（从中间截断的 assistant/tool 容易让模型困惑）
        while clean and clean[0].get("role") != "user":
            clean.pop(0)
        return [{"role": "system", "content": SYSTEM_PROMPT}] + clean

    def _run(self, text: str) -> None:
        self._emit("user", text)
        self._messages.append({"role": "user", "content": text})
        try:
            last_sig = ""
            repeat = 0
            for step in range(max(1, self.client.max_steps)):
                result = self.client.chat(self._payload_messages(), tools=TOOLS)

                if result.tool_calls:
                    self._messages.append(
                        {
                            "role": "assistant",
                            "content": result.content or "",
                            "tool_calls": result.tool_calls,
                        }
                    )
                    if result.content:
                        self._emit("assistant", result.content)
                    sig = json.dumps(
                        [(c.get("function") or {}).get("name") for c in result.tool_calls], ensure_ascii=False
                    )
                    repeat = repeat + 1 if sig == last_sig else 0
                    last_sig = sig
                    for call in result.tool_calls:
                        self._handle_tool_call(call)
                    # 防止原地打转：连着三轮调用同一批工具就直接收尾
                    if repeat >= 2:
                        self._emit(
                            "assistant",
                            "我先停一下：刚才连续调用同一批工具、没有新进展。"
                            "当前状态可以直接看上面的结果。你可以把问题说得更具体一点（比如要操作哪个抖音号、几条作品）。",
                        )
                        self._messages.append({"role": "assistant", "content": "（已停止重复调用工具）"})
                        break
                    continue

                answer = result.content or "（模型这次没有返回内容，请再试一次）"
                self._emit("assistant", answer)
                self._messages.append({"role": "assistant", "content": answer})
                break
            else:
                self._emit(
                    "error",
                    f"来回超过 {self.client.max_steps} 步还没结束，先停下来了。可以把问题拆小一点再问，"
                    "或者直接在「控制台」标签页里点运行。",
                )
        except DeepSeekError as exc:
            self._emit("error", str(exc))
        except Exception as exc:  # noqa: BLE001
            self.log.exception("智能体出错：%s", exc)
            self._emit("error", f"智能体出错：{exc}")
        finally:
            self.busy = False
            self._save()

    def _handle_tool_call(self, call: dict) -> None:
        fn = (call.get("function") or {}).get("name") or "?"
        raw_args = (call.get("function") or {}).get("arguments") or "{}"
        try:
            args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
        except Exception:  # noqa: BLE001
            args = {}
        label = self._describe_call(fn, args)
        self._emit("tool", label, {"tool": fn, "args": args})

        try:
            result = self.tools.call(fn, args)
        except Exception as exc:  # noqa: BLE001
            self.log.exception("工具 %s 执行出错", fn)
            result = {"ok": False, "error": str(exc)}

        summary = self._describe_result(fn, result)
        self._emit("tool_result", summary, {"tool": fn, "ok": bool(result.get("ok")), "result": result})

        self._messages.append(
            {
                "role": "tool",
                "tool_call_id": call.get("id") or "",
                "content": json.dumps(result, ensure_ascii=False)[:24000],
            }
        )

    # ---------------- 面向用户的措辞 ----------------
    @staticmethod
    def _describe_call(fn: str, args: dict) -> str:
        if fn == "schedule":
            act = str(args.get("action") or "list")
            if act == "save":
                return (
                    f"🔧 正在保存定时计划「{args.get('name', '?')}」：{args.get('start', '?')} 跑预设"
                    f"「{args.get('preset', '?')}」"
                    + (f"，{args.get('stop')} 自动停止" if args.get("stop") else "")
                    + "，并同步 Windows 任务计划…"
                )
            if act in ("delete", "enable", "disable", "run_now"):
                return f"🔧 定时计划 {act}：{args.get('name', '?')}…"
            if act == "log":
                return "🔧 正在读定时执行记录…"
            return "🔧 正在查看定时计划…"
        if fn == "presets":
            return f"🔧 任务预设：{args.get('action') or 'list'}…"
        if fn == "list_accounts":
            return "🔧 正在查看账号库…"
        if fn == "list_targets":
            return "🔧 正在查看目标账号库…"
        if fn == "add_target":
            return f"🔧 正在搜索并保存目标：{args.get('query', '?')}…"
        if fn == "delete_target":
            return f"🔧 正在删除目标：{args.get('target', '?')}…"
        if fn == "pin_target":
            verb = "置顶" if args.get("pinned", True) else "取消置顶"
            return f"🔧 正在{verb}目标：{args.get('target', '?')}…"
        if fn == "list_questions":
            return "🔧 正在查看常用问题…"
        if fn == "add_question":
            return f"🔧 正在添加常用问题：{args.get('text', '')[:40]}…"
        if fn == "update_question":
            return f"🔧 正在修改常用问题：{args.get('which', '?')}…"
        if fn == "delete_question":
            return f"🔧 正在删除常用问题：{args.get('which', '?')}…"
        if fn == "add_account":
            return "🔧 正在打开浏览器，准备让你扫码登录新账号…"
        if fn == "delete_account":
            return f"🔧 正在删除账号「{args.get('account', '?')}」…"
        if fn == "identify_account":
            return f"🔧 正在重新识别昵称：{args.get('account') or '全部待识别账号'}…"
        if fn == "login_account":
            return f"🔧 正在打开二维码窗口，重新登录「{args.get('account', '?')}」…"
        if fn == "browse":
            return f"🔧 准备去浏览：{args.get('where', '?')}，每个账号停留 {args.get('seconds') or 60} 秒"
        if fn == "get_console":
            return "🔧 正在查看控制台状态…"
        if fn == "read_logs":
            return f"🔧 正在读最近 {args.get('lines') or 60} 行日志…"
        if fn == "update_settings":
            return "🔧 正在修改设置：" + json.dumps(args.get("changes") or {}, ensure_ascii=False)[:80]
        if fn == "run_task":
            acts = {"like": "点赞", "collect": "收藏", "comment": "评论"}
            names = "、".join(acts.get(a, a) for a in (args.get("actions") or [])) or "?"
            acc = args.get("accounts") or "all"
            acc_txt = {"all": "全部账号"}.get(str(acc), str(acc))
            if str(acc).lower().startswith("random"):
                acc_txt = "随机 " + (str(acc).split(":")[-1] or "1") + " 个账号"
            how = "同时执行" if str(args.get("mode") or "").lower() == "parallel" else "依次执行"
            return (
                f"🔧 准备执行：目标「{args.get('target', '?')}」· {acc_txt} · {how} · "
                f"每个 {args.get('count') or 5} 条 · {names}"
                + ("（试运行）" if args.get("dry_run") else "")
            )
        if fn == "task_status":
            return "🔧 正在查询任务进度…"
        if fn == "stop_task":
            return "🔧 正在停止任务…"
        # ★ v1.0.24：登录账号（软件账号）
        if fn == "user_whoami":
            return "🔧 正在确认当前登录身份…"
        if fn == "user_list":
            return "🔧 正在列出所有登录账号…"
        if fn == "user_add":
            return f"🔧 正在新增登录账号：{args.get('account', '?')}…"
        if fn == "user_update":
            who = args.get("account") or "自己"
            return f"🔧 正在修改账号信息：{who}…"
        if fn == "user_delete":
            return f"🔧 正在删除登录账号：{args.get('account', '?')}…"
        if fn == "user_set_password":
            who = args.get("account") or "自己"
            return f"🔧 正在改密码：{who}…"
        if fn == "user_set_nickname":
            return f"🔧 正在改昵称：{args.get('nickname', '')}…"
        if fn == "user_set_avatar":
            return "🔧 正在更换头像…"
        if fn == "user_login_history":
            return "🔧 正在查看登录历史…"
        return f"🔧 调用 {fn}"

    @staticmethod
    def _describe_result(fn: str, result: dict) -> str:
        if not result.get("ok"):
            return "❌ " + str(result.get("error") or result.get("message") or "执行失败")
        if fn == "schedule":
            return "✅ " + str(result.get("message") or "定时计划已更新").replace("\n", "　")
        if fn == "presets":
            return "✅ " + str(result.get("message") or "预设已更新").replace("\n", "　")[:200]
        if fn == "list_accounts":
            names = "、".join(a["nickname"] for a in result.get("accounts", [])) or "（空）"
            return f"✅ 账号库里有 {result.get('count')} 个账号：{names}"
        if fn == "add_account":
            return "✅ Chrome 窗口已打开：请用抖音 App 扫码登录（登录成功后我会在这里告诉你）"
        if fn == "login_account":
            return "✅ " + str(result.get("message") or "二维码窗口已打开，请扫码重新登录")
        if fn == "delete_account":
            rest = "、".join(result.get("remaining") or []) or "（已经没有了）"
            return f"✅ 已删除账号：{(result.get('deleted') or {}).get('nickname', '?')}　还剩：{rest}"
        if fn == "list_targets":
            names = "、".join(t["nickname"] for t in result.get("targets", [])) or "（空）"
            return f"✅ 目标账号库里有 {result.get('count')} 个：{names}"
        if fn == "list_questions":
            names = "；".join(str(q.get("内容")) for q in result.get("questions", [])) or "（空）"
            return f"✅ 常用问题有 {result.get('count')} 条：{names}"
        if fn in ("add_question", "update_question", "delete_question"):
            return "✅ " + str(result.get("message"))
        if fn == "add_target":
            return "✅ " + str(result.get("message"))
        if fn == "delete_target":
            rest = "、".join(result.get("remaining") or []) or "（已经没有了）"
            return f"✅ {result.get('message')}　还剩：{rest}"
        if fn == "pin_target":
            return "✅ " + str(result.get("message") or "置顶状态已更新")
        if fn == "account_flag":
            return "✅ " + str(result.get("message") or "账号标记已更新")
        if fn == "identify_account":
            return "✅ " + str(result.get("message"))
        if fn == "browse":
            accs = "、".join(a["nickname"] for a in result.get("accounts", []))
            return f"✅ 已开始浏览：{accs}（每个停留 {result.get('seconds')} 秒）"
        if fn == "get_console":
            task = result.get("当前任务") or {}
            state = "在跑：" + str(task.get("账号")) if task.get("在跑") else "空闲"
            return f"✅ 控制台：{len(result.get('账号库') or [])} 个账号；{state}"
        if fn == "read_logs":
            return f"✅ 读到 {result.get('行数')} 行日志"
        if fn == "update_settings":
            if result.get("已生效"):
                return "✅ 设置已修改：" + "；".join(result["已生效"])
            return "❌ 设置没改成：" + "；".join(result.get("失败") or ["未知原因"])
        if fn == "run_task":
            accounts = "、".join(a["nickname"] for a in result.get("accounts", []))
            how = "同时执行" if result.get("parallel") else "依次执行"
            return f"✅ 已开始{how}：{accounts}（每个 {result.get('count')} 条作品）"
        if fn == "task_status":
            if result.get("running"):
                return f"✅ 正在运行：{result.get('account_name')}（{result.get('progress')}）"
            return f"✅ 当前空闲；上次结果：{result.get('result') or '无'}"
        if fn == "stop_task":
            return "✅ " + str(result.get("message"))
        # ★ v1.0.24：登录账号（软件账号）—— 统一按 message 回话
        if fn in ("user_whoami", "user_list", "user_add", "user_update", "user_delete",
                  "user_set_password", "user_set_nickname", "user_set_avatar",
                  "user_login_history"):
            return "✅ " + str(result.get("message") or "已完成").replace("\n", "　")[:300]
        return "✅ 完成"
