"""★ v1.0.9：「只盯新作品（最近 N 小时）」循环监测模式（v1.0.6 的循环监测，判定依据换了）。

★ v1.0.9 本次改动（用户点名，原话）：
    「项目**检查不到这个新作品的时间坐标**，导致点击作品后**没有进行任何操作就退出了**。
     请改成：进入作者主页时，**点进最新作品**，然后**检测左下角目标账号昵称右边的时间**
     （截图：`@哄不好的咪咪 · 14小时前`）来判断要不要对该作品进行推荐/点赞/收藏/评论。
     这个判断的时间**可以在控制台设置，单位是小时，默认 2 小时**。」
    · **时间来源**：作品页**左下角作者信息行**里 `·` 后面那段（真机 dump 校准：
      `#video-info-wrap/[data-e2e="video-info"]` → `div.account` →
      `div.account-name`（`@昵称`）+ `div.video-create-time > span.time`（`· 14小时前`））；
      老办法（`发布时间：YYYY-MM-DD HH:MM:SS`）降级成**兜底**；都读不到 → **不做**并记原文。
    · **判定**：`年龄小时数 <= actions.new_works_max_age_hours`（默认 2，可小数）**且** id 没做过
      → 做 推荐+点赞+收藏+评论；否则**跳过这一条**（继续看下一条，一轮最多 `new_works_scan_count`
      = 默认 3 条，只为容忍**置顶**旧作品）；**0/负 = 回退旧的"是否今天"日历判定**（日志说明）。
    · **绝不**再"读不到时间就什么都不做直接退出"。
    · 老约束一条没动：推荐进入方式 / 按 P 只一次 / 绝不暂停视频 / 点赞收藏先读状态只点一次 /
      评论三步 / 同窗口换标签 / 平时最小化 / 异常降级记日志。

用户口径（v1.0.6 起沿用，判定依据按上面那条改了）：

    勾选后：操控操作号进入目标账号主页 → **点开作品读左下角作者行的时间** →
    够新且没做过 → 做**推荐方式的推荐+点赞+收藏+评论** →
    全部处理完 → 回大厅进**推荐页面**按设置时间浏览 → 时间到**再次以推荐方式进目标主页检测**：
    没有够新的就继续在推荐页浏览（循环等待）；有就对**新作品**继续做推荐+点赞+收藏+评论 →
    这样一直循环，**直到控制台设置的时间到** 或 **不设时间就直到手动停止**。

五条已确认口径：
  ① **去重**：记住**已处理过**的作品 id（`data/new_works_state.json`，跨天自动清空），下一轮不重复做；
  ② **判定 = 左下角作者行时间算出的年龄 + 新 id 双重判定**：年龄 <= 阈值 且 id 不在已处理集合里；
     两边不一致就不做（**宁可不做也不猜**）；
  ③ **多个目标账号轮流盯**（round-robin）：目标A 检测→处理→推荐页浏览→目标B 检测→处理→浏览→回到A…；
  ④ **检测间隔 = "推荐页浏览时间"**（就用现有那套 `actions.gap_*` 设置，不新增第二个间隔）；
     推荐页浏览仍是**每 30 秒滑一个、不互动**（复用 runner.open_lobby_recommend / _wait_recommend）；
  ⑤ **停止方式**：控制台填运行分钟数；填 0 或留空 = 不限时直到手动停止（点「⏹ 停止运行」秒停）。

真机校准结论（2026-10-16）：
  · **作者主页九宫格里没有发布时间文案**（44 条作品，卡片上只有"置顶 / 播放量 / 标题"）
    —— `tools/_t200_v106_profile_time.py`，debug/ 有 dump；
  · **作品页（推荐版式）左下角作者行有时间**：`@示例账号 · 7月11日 图文` /
    `@示例账号 · 17小时前 图文`，真实属性路径见 `selectors.WORK_AUTHOR_TIME_JS`
    —— `tools/_t231_v109_author_time.py`，debug/20261016-10*-v109-work-detail.html 有 dump；
  · 所以流程是：**用"推荐的进入方式"（从作者主页点该作品卡片）**进作品页 →
    读左下角作者行的时间 → 判定 → 够新就**就地**做推荐/点赞/收藏/评论，
    太旧/读不出就**跳过这一条**继续看下一条（受 scan_count 限制）。

模块分工：
  · 纯逻辑（时间文案解析 / 状态文件 / 去重 / 阈值判定）在**本模块**，没有浏览器也能单测；
  · "浏览器动作"全部走 `LoopHooks` 注入：默认实现才碰 Playwright，
    单测直接换成假 page / 假钩子（用例见 tools/_t201_v106_new_works.py 与 tools/_t230_v109_unit.py）。
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

from .interrupt import sleep_interruptible

# ============================================================
#  日志文案（用户点名的逐字格式，单测直接断言这些字符串）
# ============================================================
START_LOG = "【新作品模式】开始：目标 %d 个，运行 %s 分钟（0=不限时）"
ROUND_CHECK_LOG = "第 %d 轮：检测目标「%s」主页…"
TODAY_COUNT_LOG = "今天新作品：%d 个（时间文案=今天）"
NO_NEW_LOG = "没有够新的作品（都不在阈值小时内 / 或读不出时间）→ 回推荐页浏览等待"
NEW_WORK_LOG = "【新作品 %d/%d】%s（时间文案=%s）"
NEW_WORK_DONE_LOG = "【新作品 %d/%d】%s 处理完成：推荐=%s 点赞=%s 收藏=%s 评论=%s"
TARGET_ROUND_LOG = "本轮目标「%s」：候选 %d 个（已处理 %d 个）"
TARGET_FAIL_LOG = "目标「%s」这一轮没做成（%s）→ 跳过它，继续下一个目标（不退出模式）"
ROUND_END_LOG = "第 %d 轮结束（已运行 %.1f 分钟；累计处理 %d 个作品）"
END_LOG = "【新作品模式】结束：运行 %.1f 分钟，共处理 %d 个作品"
END_REASON_TIME = "到点了（运行满 %s 分钟）"
END_REASON_STOP = "收到「停止运行」"
END_REASON_ERROR = "出错退出：%s"
BROWSE_LOG = "回大厅 → 进推荐页浏览（%s 秒，每 %.0f 秒滑一个、不互动）"
DEDUPE_LOG = "第 %d 条 [%s] 今天已经处理过 → 跳过（去重，不再点赞/收藏/评论）"
OLD_WORK_LOG = "第 %d 条 [%s] 的时间文案=%s → 不是今天，不做（宁可不做也不猜）"
OLD_STOP_LOG = "第 %d 条已经不是今天发的（主页列表从新到旧）→ 后面的更旧，本轮不再往下看"
UNKNOWN_WORK_LOG = "第 %d 条 [%s] 读不出时间文案 → 跳过这条（宁可不做也不猜）"
NO_TIME_TEXT_LOG = "主页卡片上没有时间文案（真机校准结论）→ 用**推荐的进入方式**点开作品读发布时间"
HIT_WORK_LOG = "第 %d 条 [%s] 时间文案=%s（来源=%s）→ 今天发布的，开始做推荐/点赞/收藏/评论"
CONSEC_FAIL_LOG = "连续 %d 个作品处理失败 → 休息 %d 秒再继续（降低风控）"

# ============================================================
#  ★ v1.0.14：合并「养号监测」到本引擎（别名保留）+ 三个缺陷修复
# ------------------------------------------------------------
#  用户原话要点：
#    ①「只盯新作品」做完一个作品后**没有返回大厅推荐页按设置时间浏览**，而是又打开作者主页做下一个；
#    ② 第一轮巡查做完后**停在「精选」大厅不动了**，应该是**返回推荐页浏览**再继续监测；
#    ③「养号监测」不对目标新作品做四连、不回大厅、不用播放器右侧下箭头切下一个视频、
#      不能多目标、不能多操作号多开。
#  口径（用户已逐条确认）：
#    · 「养号监测」并入「只盯新作品」= **同一个引擎**（保留"养号监测"作为**别名**）；
#    · 四连 = 推荐（按 P 一次）→ 点赞 → 收藏 → 评论；
#    · 作品之间 / 一轮结束 → **回推荐页用上下滑动浏览**（每 30 秒滑一个、不互动、可中断）；
#    · 目标作品之间 → **播放器右侧上下箭头**（`video-switch-next-arrow` / ArrowDown）每 30 秒切一个，
#      切完**必须校验作品 id 变了**（没变 → 重试一次并记录）。
# ============================================================
#: 四连顺序与中文名（推荐 = 按 P 一次；日志与单测都按这个顺序断言）
FOUR_ACTIONS = (("recommend", "推荐"), ("like", "点赞"), ("collect", "收藏"), ("comment", "评论"))
#: 别名映射：说"养号监测"就是跑同一个引擎（用户要求保留这个说法）
MONITOR_ALIAS = "养号监测"
MERGE_ALIAS_LOG = "「养号监测」= 「%s」的**别名** → 跑的是同一个引擎（v1.0.14 合并）"
#: 控制台的名字（用户点名）
MERGED_MODE_NAME = "新作品监测（推荐四连）"
#: ★ v1.0.18：推荐模式的**标签页生命周期** —— 作品做完先关作者主页标签，再回推荐页浏览
CLOSE_PROFILE_LOG = "【作品 %d/%d】完成 → 关闭作者主页标签（关闭前 %d 个标签 → 关闭后 %d 个）"
CLOSE_PROFILE_FAIL_LOG = "关闭作者主页标签失败（继续流程，不抛异常）：%s"
CLOSE_PROFILE_KEEP_LOG = "作者主页标签正在使用中（当前工作页）→ 本轮不关它"
RECOMMEND_TAB_OPEN_LOG = "推荐页标签已就绪（%s）→ 这一段浏览就在这个推荐页标签里做"
RECOMMEND_TAB_REUSE_LOG = "复用已有的推荐页标签（%s）"
RECOMMEND_TAB_FIX_LOG = "落在「精选」( %s ) → 按用户口径纠正回推荐页（?recommend=1）"
RECOMMEND_TAB_FIXED_LOG = "已从「精选」纠正回推荐页（url=%s，非精选）"
REOPEN_PROFILE_LOG = "推荐页浏览结束 → 重新打开作者主页（第 %d 次进入）"
REOPEN_PROFILE_FALLBACK_LOG = "按已知作者主页链接没打开（%s）→ 退回常规进入流程（搜索 → 主页）"
REOPEN_PROFILE_DEAD_LOG = "重新打开作者主页失败 → 本轮不再往下做（下一条/下一轮再试）"
#: 每个作品处理完 → 回推荐页浏览
WORK_DONE_BROWSE_LOG = "【作品 %d/%d】%s 完成 → 回推荐页浏览 %s 分钟（每 30 秒滑一个）…"
WORK_BROWSE_END_LOG = "推荐页浏览结束（滑了 %d 次）→ %s"
WORK_BROWSE_NEXT_LOG = "进入下一个作品"
WORK_BROWSE_LOOP_LOG = "进入下一轮检测"
WORK_BROWSE_TARGET_LOG = "回到目标「%s」主页，继续处理还没做的作品"
#: 一轮结束 → **必须回到推荐页**（绝不停在「精选」）
LOOP_BACK_LOG = "【第 %d 轮结束】回大厅 → 回到推荐页（?recommend=1，绝不停在「精选」）…"
LOOP_BACK_OK_LOG = "已回到推荐页（url=%s，非精选）"
LOOP_BACK_JINGXUAN_LOG = "落到了「精选」(%s) → 按用户口径纠正回推荐页（?recommend=1）…"
LOOP_BACK_JINGXUAN_FIXED_LOG = "已从「精选」纠正回推荐页（url=%s，非精选）"
LOOP_BACK_JINGXUAN_FAIL_LOG = "纠正后 url 仍是精选 (%s) → 用首页推荐地址再试一次"
LOOP_BACK_BROWSE_LOG = "回到推荐页 → 按设置时长浏览 %s 分钟（每 30 秒滑一个、不互动）…"
LOOP_BACK_BROWSE_END_LOG = "推荐页浏览结束（滑了 %d 次）→ 进入下一轮检测"
JINGXUAN_TEXT = "/jingxuan"

# ============================================================
#  ★ v1.0.19（本次）③④⑤⑥：一次检测 N 个 / 每轮从最新开始 / 打开主页不弹窗 / 秒停
# ------------------------------------------------------------
#  用户口径（逐条确认）：
#    ③「控制台新增输入（默认 1，可设 2、3…，建议上限 10）」→ 一次检测 N 个作品；
#       流程 = 进作者主页 → 从**第 1 张（最新）**开始点卡片 → 读左下角时间 → 判定：
#              够新且没做过 → 做四连；不符合 → 回作者主页点第 i+1 张卡片继续；
#              检测满 N 个 或 列表到头 → 回推荐页浏览 → 下一轮。
#    ④ 监测时打开目标主页**不再弹窗**（除 login / captcha / manual 外一律不置前、不恢复可见）；
#    ⑤ 每轮都从**最新作品**开始（已做过的跳过，但**占**这 N 个的配额 —— 按用户字面意思实现）；
#    ⑥ 强制停止要可靠（≤1 秒），停止后统一收尾并写 `已停止（用时 X 分 Y 秒）`。
# ============================================================
#: 一轮检测条数（用户点名的形态：`本轮检测条数=N（第 1 个：太旧跳过；第 2 个：符合 → 做）`）
CHECK_COUNT_LOG = "本轮检测条数=%d（%s）"
#: 检测满 N 个 → 回推荐页浏览（用户点名的形态）
CHECK_LIMIT_BACK_LOG = "已检测满 %d 个 → 回推荐页浏览"
#: 每轮开头：从最新作品开始检测（用户点名的形态）
ROUND_FROM_NEWEST_LOG = "第 %d 轮：从最新作品开始检测（第 1 张：%s）"
#: 单个作品的判定结论（拼进 CHECK_COUNT_LOG 的括号里）
CHECKED_FRESH_LOG = "第 %d 个：符合 → 做"
CHECKED_OLD_LOG = "第 %d 个：太旧跳过"
CHECKED_WORKED_LOG = "第 %d 个：已做过跳过"
CHECKED_UNREAD_LOG = "第 %d 个：时间读不出跳过"
CHECKED_FAIL_LOG = "第 %d 个：失败"
#: ★ 停止后统一收尾的日志（用户点名要这一行）
STOP_DONE_LOG = "已停止（用时 %d 分 %d 秒）"
#: ★ 打开目标主页 / 新开标签之后**复核最小化**用的 reason（日志里能对账）
ENFORCE_AFTER_OPEN_REASON = "进入目标主页后（复核最小化，绝不弹窗）"
#: 目标作品之间：播放器右侧的上下箭头（点一下就切下一条）
ARROW_PREP_LOG = "回推荐页浏览结束 → 回到目标作品列表准备切到下一个作品"
ARROW_SWITCH_LOG = "目标作品浏览：点右侧下箭头切到下一个作品（第 %d 次，30 秒到）"
ARROW_PRESS_LOG = "按下 ArrowDown（右侧下箭头兜底；真机 dump 校准）→ 等下一条作品出现"
ARROW_OK_LOG = "已切换到作品 %s"
ARROW_RETRY_LOG = "切换后作品 id 没变（还是 %s）→ 重试一次（再点一次右侧下箭头）"
ARROW_FAIL_LOG = "重试后作品 id 仍未变化（还是 %s）→ 记下来，继续按流程走"
ARROW_NOE2E_LOG = "没找到右侧下箭头（video-switch-next-arrow）→ 改用键盘 ArrowDown"
ARROW_JS = r"""
() => {
  const clean = (t) => String(t == null ? '' : t).replace(/\s+/g, ' ').trim();
  const vis = (el) => { try { const r = el.getBoundingClientRect();
      if (!r || r.width < 6 || r.height < 6) return false;
      const st = getComputedStyle(el);
      return st.display !== 'none' && st.visibility !== 'hidden' && Number(st.opacity) !== 0; }
    catch (e) { return false; } };
  const out = { next: null, prev: null, next_how: '', prev_how: '' };
  const want = {
    next: ['video-switch-next-arrow', 'video-next', 'feed-switch-next', 'video-player-next'],
    prev: ['video-switch-prev', 'video-prev', 'feed-switch-prev', 'video-player-prev'],
  };
  for (const kind of ['next', 'prev']) {
    for (const e of want[kind]) {
      let el = null;
      try { el = document.querySelector('[data-e2e="' + e + '"]'); } catch (err) { el = null; }
      if (el && vis(el)) { out[kind] = e; out[kind + '_how'] = 'e2e(' + e + ')'; break; }
    }
  }
  if (!out.next) {
    const words = ['下一个', '下一条'];
    let best = null;
    for (const el of Array.from(document.querySelectorAll('button,div,span,a,[role="button"]'))) {
      const aria = el.getAttribute('aria-label') || '';
      const title = el.getAttribute('title') || '';
      let own = '';
      try { for (const n of Array.from(el.childNodes || [])) if (n.nodeType === 3) own += n.nodeValue || ''; } catch (err) {}
      own = clean(own);
      const blob = aria + ' ' + title + ' ' + own;
      if (!words.some((w) => blob.indexOf(w) >= 0)) continue;
      const r = (() => { try { const b = el.getBoundingClientRect(); return b; } catch (err) { return null; } })();
      if (!r || r.width < 8 || r.height < 8 || !vis(el)) continue;
      // "右侧"优先：视口右半边 + 竖直方向靠中间
      const rightish = r.left > (window.innerWidth * 0.5);
      if (!best || (rightish && !best.rightish)) {
        best = { el: el, rightish: rightish, how: 'text/aria(' + (aria || title || own) + ')' };
      }
    }
    if (best) { out.next = best.how; out.next_how = best.how; }
  }
  return out;
}
"""
#: 检测条数跟随「每个目标 N 条作品」（= runner 的 max_videos），用户点名
SCAN_FROM_MAX_VIDEOS_LOG = "检测条数跟随「每个目标 %d 条作品」（max_videos）"
#: 今天四连都做过的 → 跳过（去重的第三道保险）
FOUR_DONE_SKIP_LOG = "作品 %s 今天推荐/点赞/收藏/评论都做过了 → 跳过（每个作品处理完立刻落盘的去重）"
#: ★ v1.0.14：合并后的模式名（= 别名映射的落点）
MERGE_NOTE_LOG = "「养号监测」已并入「新作品监测（推荐四连）」（同一个引擎；旧配置/旧状态文件照旧读）"

# ============================================================
#  ★ v1.0.11：长循环的「存活判定 + 有界恢复/退出」
# ------------------------------------------------------------
#  用户报的现象：
#    「控制台求值异常，而且浏览器窗口也关闭了」——
#    日志每秒一条 `eval_js 求值异常：Target page, context or browser has been closed`，
#    循环继续在死页面上跑，永远不自愈。
#  修法：判定**优先于**求值；发现页面/浏览器已死 →
#    一条 WARNING → 有界地重新走一遍打开流程（最多 3 次）→ 成功就继续当前模式
#    （已处理状态 / 轮次 / 剩余时间全部保留）；连续失败 3 次 → **干净结束**该模式。
# ============================================================
#: 恢复失败后"干净结束"的结束原因（**不是**"被停止"）
END_REASON_RECOVER = "多次无法恢复浏览器（连续 3 次重开都失败）"
#: 恢复日志里的模式名（用户点名：「只盯新作品」）
NEW_WORKS_MODE_LABEL = "「只盯新作品」"
#: 恢复日志里的"东西"名词（`已处理 N 个新作品`）
RECOVER_NOUN = "新作品"
#: 页面已关闭时不再往日志里写 DEBUG 的说明（排查时能看出"已短路"）
PAGE_GONE_DEBUG_SKIP = "页面/浏览器已关闭 → eval_js 直接短路（不打印 DEBUG，交给恢复逻辑）"

# ============================================================
#  ★ v1.0.9：判定依据改成"作品页**左下角作者行**的时间"+ **小时阈值**
#  （用户原话：点进最新作品 → 检测左下角目标账号昵称右边的时间 `@昵称 · 14小时前`
#    → 在控制台按小时设置（默认 2 小时）→ 够新且没做过才推荐+点赞+收藏+评论）
# ============================================================
#: 时间来源（唯一的第一手判据）
TIME_SRC_AUTHOR_ROW = "作品页左下角作者行"
#: 年龄 <= 阈值 → 要对它做推荐+点赞+收藏+评论
NEW_BY_AGE_LOG = "作品 %s 发布时间=「%s」（≈%.1f 小时前）<= 阈值 %.1f 小时 → 够新，开始做推荐/点赞/收藏/评论"
#: 太旧 → 跳过（用户点名的逐字格式）
SKIP_OLD_LOG = "作品 %s 发布时间=「%s」（≈%.1f 小时前）> 阈值 %.1f 小时 → 跳过"
#: 解析不出来 → 一律"不做"，但把**原始文案**记下来方便以后校准
UNPARSED_LOG = "作品 %s 左下角时间原文=「%s」→ **解析不出时间**（宁可不做也不猜）→ 跳过这条"
#: 阈值 0/负 → 回退旧的"今天"日历判定
THRESHOLD_FALLBACK_LOG = ("actions.new_works_max_age_hours=%s（<=0）→ **回退旧的「是否今天」日历判定**"
                          "（控制台填小时数即可启用新的小时判定，默认 2）")
#: 本轮扫描上限（容忍置顶旧作品）
SCAN_LIMIT_LOG = ("本轮已看过 %d 条（本轮检测条数=%d，主页是「新的在上」，只为容忍**置顶**旧作品）"
                  "→ 停止本轮扫描")
#: ★ v1.0.10（P2，用户原话）：「在作者的作品那里检测，**要根据选择的作品条数来决定一次性检测的个数**」+
#:   「**工作过的要跳过**」→ 这一行必须写清"本轮检测几条、其中几条因为今天已经工作过而跳过"
SCAN_COUNT_LOG = ("本轮检测条数=%s %d 条（已工作过 %d 条跳过，不占额度）"
                  "｜候选共 %d 条，按列表从上到下依次看")
#: 条数来源（写进 SCAN_COUNT_LOG 的 %s）
SCAN_SRC_USER = "用户设置"
SCAN_SRC_FALLBACK = "回退默认(用户没设作品条数)"
#: ★ v1.0.10：由于用户没设 max_videos（或设成 0/负数）而回退到 new_works_scan_count 时说明一句
SCAN_COUNT_FALLBACK_LOG = ("用户没设「每个目标作品条数」（actions.max_videos=%s）"
                           "→ 本轮检测条数回退到 actions.new_works_scan_count=%d 条")
#: ★ v1.0.10（P2 用户点名的逐字格式）：「作品 <id> 今天已工作过 → 跳过」
WORKED_SKIP_LOG = "作品 %s 今天已工作过 → 跳过（不占本轮的检测条数额度）"
#: 太旧时结束本轮（旧"今天"判定用；新小时判定只受 scan_count 限制）
ALL_OLD_STOP_LOG = "连续 %d 条都比 %.1f 小时旧 → 后面的更旧，本轮不再往下看"
#: 给 log 用的显示文案：阈值
THRESHOLD_SHOW = "阈值 %s 小时"

#: 状态文件名（相对项目根目录；★ 不碰用户的 accounts/ data/ 里别的东西）
STATE_FILE = "data/new_works_state.json"

#: 没有时间文案时，"宁可不做也不猜"的那一类
UNKNOWN = "unknown"


# ============================================================
#  一、时间文案判定（纯函数，单测直接喂字符串）
# ============================================================
#: 明确表示"今天"的文案
_TODAY_PATTERNS = (
    re.compile(r"^刚刚$"),
    re.compile(r"^刚才$"),
    re.compile(r"^今天(\s+\d{1,2}:\d{1,2})?$"),
    re.compile(r"^\d{1,3}\s*秒前$"),
    re.compile(r"^\d{1,3}\s*分钟前$"),
    re.compile(r"^\d{1,3}\s*小时前$"),
)
#: 明确表示"不是今天"的文案
_OLD_PATTERNS = (
    re.compile(r"^昨天(\s|·|$)"),
    re.compile(r"^前天(\s|·|$)"),
    re.compile(r"^\d{1,4}\s*天前$"),
    re.compile(r"^\d{1,3}\s*周前$"),
    re.compile(r"^\d{1,3}\s*个月前$"),
    re.compile(r"^\d{1,4}\s*年前$"),
)
#: 绝对日期：发布时间：2026-07-11 20:07:16 / 2026-07-11 / 07-11
_ABS_FULL = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})")
_ABS_MD = re.compile(r"^(\d{1,2})-(\d{1,2})$")
_ABS_CN = re.compile(r"^(\d{1,2})月(\d{1,2})日$")

# ============================================================
#  ★ v1.0.9：时间文案 → **年龄小时数**（纯函数，单测直接喂字符串）
# ============================================================
#: 分隔符：作者行是 `@昵称 · 14小时前`；老写法是 `23小时前·河北`（带 IP 属地）
_TIME_SEPS = ("·", "｜", "|", "•", "・", "‧")

#: `4小时前` / `4 小时前` / `4h前`
_AGE_HOURS = re.compile(r"^(\d+(?:\.\d+)?)\s*(?:小时|個小時|个小时|h|H)前$")
#: `30分钟前`
_AGE_MINUTES = re.compile(r"^(\d+(?:\.\d+)?)\s*(?:分钟|分鐘|分)前$")
#: `45秒前`
_AGE_SECONDS = re.compile(r"^(\d+(?:\.\d+)?)\s*秒前$")
#: `3天前`
_AGE_DAYS = re.compile(r"^(\d+(?:\.\d+)?)\s*天前$")
#: `2周前` / `3个月前` / `1年前`（粗算，只当"很旧"用）
_AGE_WEEKS = re.compile(r"^(\d+(?:\.\d+)?)\s*(?:周|星期|週)前$")
_AGE_MONTHS = re.compile(r"^(\d+(?:\.\d+)?)\s*个?月前$")
_AGE_YEARS = re.compile(r"^(\d+(?:\.\d+)?)\s*年前$")
#: `刚刚` / `刚才` / `刚刚发布`
_AGE_JUST_NOW = re.compile(r"^(?:刚刚|刚才|刚发布|刚刚发布|刚刚更新)$")
#: `今天` / `今天 08:12` / `今天08:12`
_AGE_TODAY = re.compile(r"^今天(?:\s*(\d{1,2}):(\d{1,2}))?$")
#: `昨天` / `昨天 20:07` / `昨天20:07`
_AGE_YESTERDAY = re.compile(r"^昨天(?:\s*(\d{1,2}):(\d{1,2}))?$")
#: `前天`
_AGE_BEFORE_YESTERDAY = re.compile(r"^前天(?:\s*(\d{1,2}):(\d{1,2}))?$")

#: 用户点名的写法都要认（单测⑥直接用这个列表遍历）
AGE_SAMPLES: tuple[str, ...] = (
    "刚刚", "X分钟前", "X小时前", "昨天", "前天", "X天前",
    "MM-DD", "YYYY-MM-DD", "X月X日", "今天 HH:MM",
)


def split_author_time_text(raw: Any) -> str:
    """★ v1.0.9：作者行 `@昵称 · 14小时前` → 取 **`·` 后面那段**（= 发布时间文案）。

    真机形态（用户给的截图）：`@哄不好的咪咪 · 14小时前`（左下角作者信息行）。
    另外也兼容：
      · 没有 `·` → 原样返回（清洗后）；
      · 老写法 `23小时前·河北`（**时间在 `·` 前面**，后面是 IP 属地）→ 取时间那一段，
        绝不能把 `河北` 当成发布时间（这就是"取 `·` 后面"的兜底顺序：先看后面能不能当时间文案，
        不能再回头看前面那一段）。
    """
    s = str(raw or "").strip()
    s = re.sub(r"\s+", " ", s)
    if not s:
        return ""
    # 去掉开头的 @（`@昵称` 形式）
    s = s.lstrip("@").strip()
    parts = [p.strip() for p in re.split("[" + re.escape("".join(_TIME_SEPS)) + "]", s) if p.strip()]
    if not parts:
        return ""
    if len(parts) == 1:
        return clean_time_text(parts[0])
    # ① `·` 后面那段（用户要的就是这个）
    tail = parts[-1]
    if text_age_hours(tail) is not None:
        return clean_time_text(tail)
    # ② 后面那段不是时间 → 回头看前面那一段（`23小时前·河北` 这种老写法）
    for p in reversed(parts[:-1]):
        if text_age_hours(p) is not None:
            return clean_time_text(p)
    # ③ 都不是时间 → 返回最后一段（调用方会判"解析不出"并跳过）
    return clean_time_text(tail)


def text_age_hours(text: Any, now: datetime | None = None) -> float | None:
    """★ v1.0.9：发布时间文案 → **年龄小时数**；解析不出来 → None（一律"不做"）。

    认这些写法（用户点名的都要认）：
      · `刚刚` ≈ 0；`45秒前` = 45/3600；`30分钟前` = 0.5；`14小时前` = 14；
      · `昨天` ≈ 24（按"**至少 24 小时**"处理，见下）；`前天` ≈ 48；`3天前` = 72；
      · `MM-DD` / `YYYY-MM-DD` / `X月X日` → 按**自然日差**算（把该日 00:00 与今天 00:00 的天数差
        当成"至少这么多天" → 年龄 = max(天数差, 0) * 24 + 12，也就是**当作那天中午发的**，
        避免把"今天早上发的"算成 0 小时而误判）；
      · `今天 HH:MM` → 今天该时刻到现在的真实小时数（**未来时刻按 0 处理**）；
      · `今天` = 0。

    ⚠ `昨天` 一律按 **24 小时**（"至少 24 小时"）：文案里没有具体时刻，
      保守起见取"最年轻"的那个可能值，所以昨天的作品在阈值 2 小时下**一定**判为"太旧"。
      真机上要更精确就等 `发布时间：YYYY-MM-DD HH:MM:SS` 的兜底来源。
    ⚠ 标题里含"今天"的（`今天元宵节`）不算时间文案（必须**整段**匹配）。
    """
    s = clean_time_text(text)
    if not s:
        return None
    base = now or datetime.now()

    # ① 绝对日期（`2026-07-11` / `07-11` / `7月11日`）
    d = text_date(s, base.date())
    if d is not None:
        days = (base.date() - d).days
        if days < 0:
            # `12-31` 这种没有年份的：可能是**去年**的 → 往前挪一年（绝不把未来当"刚发"）
            try:
                d = d.replace(year=d.year - 1)
                days = (base.date() - d).days
            except ValueError:
                return None
        return max(0.0, float(days)) * 24.0 + 12.0

    # ② `刚刚`
    if _AGE_JUST_NOW.match(s):
        return 0.0

    # ③ `今天` / `今天 HH:MM`
    m = _AGE_TODAY.match(s)
    if m:
        if not m.group(1):
            return 0.0
        return _hours_since_today(int(m.group(1)), int(m.group(2)), base)

    # ④ `昨天` / `前天`（没有时刻 → 按"至少 24 / 48 小时"）
    if _AGE_YESTERDAY.match(s):
        return 24.0
    if _AGE_BEFORE_YESTERDAY.match(s):
        return 48.0

    # ⑤ 相对时间
    for pat, factor in (
        (_AGE_SECONDS, 1.0 / 3600.0),
        (_AGE_MINUTES, 1.0 / 60.0),
        (_AGE_HOURS, 1.0),
        (_AGE_DAYS, 24.0),
        (_AGE_WEEKS, 24.0 * 7.0),
        (_AGE_MONTHS, 24.0 * 30.0),
        (_AGE_YEARS, 24.0 * 365.0),
    ):
        m = pat.match(s)
        if m:
            try:
                return max(0.0, float(m.group(1)) * factor)
            except (TypeError, ValueError):
                return None
    return None


def _hours_since_today(hh: int, mm: int, now: datetime) -> float:
    """`今天 HH:MM` → 距现在的小时数（未来时刻按 0；出错按 0）。"""
    try:
        t = now.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
    except (TypeError, ValueError):
        return 0.0
    secs = (now - t).total_seconds()
    return max(0.0, float(secs) / 3600.0)


def author_time_text(raw_row: Any, time_text: Any = "", now: datetime | None = None) -> str:
    """★ v1.0.9：把"作者行原文"和"真实属性读到的文案"合成一条**发布时间文案**。

    优先级（真实属性优先，文案兜底 —— 用户要求）：
      ① `time_text`（JS 从作者行的 `·` 后面 / time 元素真实属性读到的）能解析 → 用它；
      ② 否则用 `raw_row`（整个作者行的可见文案 `@昵称 · 14小时前`）里 `·` 后面那段；
      ③ 都解析不出来 → 返回**最像时间的那段原文**（调用方会记日志 + 跳过）。
    """
    for cand in (clean_time_text(time_text), split_author_time_text(raw_row)):
        if cand and text_age_hours(cand, now) is not None:
            return cand
    for cand in (clean_time_text(time_text), split_author_time_text(raw_row)):
        if cand:
            return cand
    return ""


def new_works_max_age_hours(cfg) -> float:
    """★ v1.0.9：配置里的"小时阈值"（**0 / 负 / 写坏 = 0** → 回退旧的"今天"判定）。"""
    acts = getattr(cfg, "actions", cfg)
    fn = getattr(acts, "new_works_max_age_hours_value", None)
    if callable(fn):
        try:
            return float(fn() or 0)
        except Exception:  # noqa: BLE001
            return 0.0
    try:
        return float(getattr(acts, "new_works_max_age_hours", 0) or 0)
    except (TypeError, ValueError):
        return 0.0


def new_works_scan_count(cfg) -> int:
    """★ v1.0.10：一轮最多"点开看"几条作品。

    优先级（用户原话：「在作者的作品那里检测，**要根据选择的作品条数来决定一次性检测的个数**」）：
      ① **用户设置的作品条数** `actions.max_videos`（控制台「每个目标处理多少作品」那个框，
         也可能是 `target.max_videos`）—— 用户明确设了（>0）就用它；
      ② 没设（0/负/缺失/写坏）→ 回退 `actions.new_works_scan_count`（默认 3）。
    返回值永远 >= 1。
    """
    fallback = 3
    acts = getattr(cfg, "actions", cfg)
    fn = getattr(acts, "new_works_scan_count_value", None)
    if callable(fn):
        try:
            fallback = max(1, int(fn() or 3))
        except Exception:  # noqa: BLE001
            fallback = 3
    else:
        try:
            fallback = max(1, int(getattr(acts, "new_works_scan_count", 3) or 3))
        except (TypeError, ValueError):
            fallback = 3
    user_n = _user_video_count(cfg)
    return user_n if user_n > 0 else fallback


def _user_video_count(cfg) -> int:
    """用户设置的「每个目标 N 条作品」（`actions.max_videos`）；**没设 → 0**。

    "设过没有"只看 `actions.max_videos_explicit`（★ v1.0.10 新增字段）：
      · `Config.load()` 读到 YAML 里**真的有** `actions.max_videos` → True；
      · 控制台 / CLI `--max-videos` / 智能体改过 → 也置 True（见 cli.py）。
    这样"没设（内置默认 1）"与"用户设成 1"能被区分开：前者回退 new_works_scan_count。
    """
    holder = getattr(cfg, "actions", None)
    if holder is not None:
        fn = getattr(holder, "max_videos_value", None)
        if callable(fn):
            try:
                v = int(fn() or 0)
            except Exception:  # noqa: BLE001
                v = 0
            if v > 0 and (v > 1 or bool(getattr(holder, "max_videos_explicit", False))):
                return v
        try:
            raw = getattr(holder, "max_videos", None)
            explicit = bool(getattr(holder, "max_videos_explicit", False))
        except Exception:  # noqa: BLE001
            raw, explicit = None, False
        try:
            v = int(raw)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            v = 0
        # 内置默认是 1 → ">1" 一定是用户设的；"==1" 必须看 explicit 标记
        if v > 0 and (v > 1 or explicit):
            return v
    # 目标级也有一个（有些流程把条数记在目标上）；这个只能"有 >0 就算设过"
    tgt = getattr(cfg, "target", None)
    if tgt is not None:
        try:
            tv = int(getattr(tgt, "max_videos", 0) or 0)
        except (TypeError, ValueError):
            tv = 0
        if tv > 0:
            return tv
    return 0


def scan_count_source(cfg) -> str:
    """本轮检测条数的**来源**（写日志用）：`用户设置` / `回退默认`。"""
    return "用户设置" if _user_video_count(cfg) > 0 else "回退默认"


def is_fresh_enough(age_hours: float | None, threshold_hours: float) -> bool:
    """★ v1.0.9：年龄 <= 阈值 才算"够新"（**含等于**：2小时前 + 阈值 2 → 执行）。

    解析不出来（None）或阈值为 0/负（= 回退旧判定，调用方走 is_today_text）→ False。
    """
    try:
        age = float(age_hours)  # type: ignore[arg-type]
        thr = float(threshold_hours)
    except (TypeError, ValueError):
        return False
    if thr <= 0:
        return False
    if age != age or age < 0:      # NaN / 负数
        return False
    return age <= thr + 1e-9



def clean_time_text(text: Any) -> str:
    """把时间文案洗干净（去空白、去"·IP属地"后缀）；读不出来就是空串。"""
    s = str(text or "").strip()
    s = re.sub(r"\s+", " ", s)
    # "23小时前·河北" 这种带 IP 属地的：只留时间部分
    for sep in ("·", "｜", "|"):
        if sep in s:
            s = s.split(sep)[0].strip()
    return s


def text_date(text: Any, today: date | None = None) -> date | None:
    """时间文案里带**绝对日期**就解析出来（没有绝对日期 → None）。

    认这三种：`发布时间：2026-07-11 20:07:16`、`2026-07-11`、`07-11`（当年）、`7月11日`（当年）。
    """
    s = clean_time_text(text)
    if not s:
        return None
    base = today or date.today()
    m = _ABS_FULL.search(s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m = _ABS_MD.match(s)
    if m:
        try:
            return date(base.year, int(m.group(1)), int(m.group(2)))
        except ValueError:
            return None
    m = _ABS_CN.match(s)
    if m:
        try:
            return date(base.year, int(m.group(1)), int(m.group(2)))
        except ValueError:
            return None
    return None


def is_today_text(text: Any, today: date | None = None) -> bool | None:
    """时间文案是不是"今天"？**三态**：True=今天 / False=明确不是今天 / None=看不出来。

    规则（用户已确认的口径 + 真机踩坑后的收紧）：
      · `刚刚` / `X分钟前` / `X小时前` / `今天` / `今天 HH:MM` → True；
      · 带绝对日期的（`发布时间：2026-07-11 …` / `2026-07-11` / `07-11` / `7月11日`）
        → 与"今天"比，**相等才算今天**（这是最硬的判据）；
      · `昨天` / `前天` / `X天前` / `X周前` / `X个月前` / `X年前` → False；
      · 其它（空串 / 看不懂的文案）→ **None**（宁可不做也不猜）。

    ⚠ 2026-10-16 真机踩过的坑：**绝不**用"字符串里含『今天』就算今天"这种模糊判断 ——
      真机上有条作品的**标题**是「今天元宵节」（2 月发的），被那种写法当成了"今天发布"，
      于是对它做了点赞/收藏/评论。现在**只认上面这些整段就是时间文案的写法**，
      `今天元宵节` 这种一律返回 None（不做）。
    """
    s = clean_time_text(text)
    if not s:
        return None
    d = text_date(s, today)
    if d is not None:
        base = today or date.today()
        return d == base
    for pat in _TODAY_PATTERNS:
        if pat.match(s):
            return True
    for pat in _OLD_PATTERNS:
        if pat.match(s):
            return False
    return None


# ============================================================
#  二、状态文件（data/new_works_state.json）
# ============================================================
def state_path(cfg) -> Path:
    """状态文件路径（cfg.abspath → 项目根/data/new_works_state.json）。"""
    try:
        return Path(cfg.abspath(STATE_FILE))
    except Exception:  # noqa: BLE001
        return Path(STATE_FILE)


def load_state(cfg=None, path: str | Path | None = None) -> dict:
    """读状态；文件不存在 / 内容坏了 / 不是字典 → 一律当空状态（**绝不抛异常**）。"""
    p = Path(path) if path is not None else (state_path(cfg) if cfg is not None else Path(STATE_FILE))
    try:
        if not p.exists():
            return {}
        raw = json.loads(p.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def save_state(data: dict, cfg=None, path: str | Path | None = None) -> bool:
    """原子落盘（先写 .tmp 再 replace）；任何失败只返回 False，**不抛异常**。

    为什么原子写：用户可能随时点「停止运行」，不能把状态文件写坏。
    """
    p = Path(path) if path is not None else (state_path(cfg) if cfg is not None else Path(STATE_FILE))
    tmp = p.with_suffix(p.suffix + ".tmp")
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)
        return True
    except Exception:  # noqa: BLE001
        try:
            if tmp.exists():
                tmp.unlink()
        except Exception:  # noqa: BLE001
            pass
        return False


def today_str(now: float | None = None) -> str:
    """今天的日期串（本地时区）：YYYY-MM-DD。"""
    if now is None:
        return date.today().isoformat()
    return datetime.fromtimestamp(float(now)).date().isoformat()


def target_key(query: Any) -> str:
    """目标账号的状态键：抖音号 / 主页链接 / 昵称 原样规范化后当键。"""
    s = str(query or "").strip()
    if not s:
        return "(没填目标)"
    s = re.sub(r"\s+", " ", s)
    if s.lower().startswith(("http://", "https://")):
        s = s.split("?")[0].rstrip("/")
    return s


def ensure_entry(data: dict, key: str, today: str) -> dict:
    """取出某个目标今天的状态记录；**跨天自动重置**（date 变了就清空 processed）。"""
    rec = data.get(key)
    if not isinstance(rec, dict) or str(rec.get("date") or "") != str(today):
        rec = {
            "date": str(today),
            "processed": [],
            "old": [],
            "last_check_ts": 0.0,
            "last_result": "",
            # ★ v1.0.14：四连各步的落盘（跨天一起重置 —— 与"今天已处理"同一个口径）
            "four_done": {},
        }
        data[key] = rec
    rec.setdefault("processed", [])
    rec.setdefault("old", [])
    rec.setdefault("four_done", {})
    if not isinstance(rec.get("processed"), list):
        rec["processed"] = []
    if not isinstance(rec.get("old"), list):
        rec["old"] = []
    if not isinstance(rec.get("four_done"), dict):
        rec["four_done"] = {}
    return rec


#: 旧「养号监测」的状态文件（用户要求：**旧状态文件能平滑迁移 / 至少不报错 + 日志说明**）
LEGACY_MONITOR_STATE_RELPATH = "data/monitor_state.json"
LEGACY_STATE_NOTE_LOG = ("发现旧「养号监测」状态文件 %s（%d 条记录）→ 已按「%s」的口径读入："
                         "上次检查时间/最新作品 id 只用于日志与提示，**今天已处理的去重仍以 "
                         "new_works 状态为准**（旧文件一个字节都没动）")
LEGACY_STATE_READ_FAIL_LOG = "读旧「养号监测」状态文件失败（忽略，不影响监测）：%s"


def migrate_monitor_state(cfg, logger, data: dict | None = None) -> dict:
    """★ v1.0.14：把旧「养号监测」状态文件**读进来**（不删不改那个文件）。

    用户口径：「旧状态文件（`data/monitor_state.json`）**能平滑迁移**到新状态
    （或至少不报错、日志说明）」。这里做的是后者 + 前者的一部分：
      · 读不出来 / 文件不存在 / 内容坏了 → **一律不报错**，只记一条 DEBUG；
      · 读出来了 → 记一条说明日志（含记录条数），并把"每个（操作号｜目标）的上次检查时间"
        挂进新状态（`legacy_monitor` 键），方便合并后的引擎第一轮就知道"上次查到哪儿"。
    """
    out = data if isinstance(data, dict) else {}
    try:
        p = cfg.abspath(LEGACY_MONITOR_STATE_RELPATH) if hasattr(cfg, "abspath") \
            else Path(LEGACY_MONITOR_STATE_RELPATH)
    except Exception:  # noqa: BLE001
        p = Path(LEGACY_MONITOR_STATE_RELPATH)
    try:
        if not Path(p).exists():
            return out
        raw = json.loads(Path(p).read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or not raw:
            return out
        out["legacy_monitor"] = {
            "source": str(p),
            "count": len(raw),
            "read_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "entries": {str(k): v for k, v in list(raw.items())[:200] if isinstance(v, dict)},
        }
        if logger is not None:
            logger.info(LEGACY_STATE_NOTE_LOG, str(p), len(raw), MERGED_MODE_NAME)
    except Exception as exc:  # noqa: BLE001
        if logger is not None:
            try:
                logger.info(LEGACY_STATE_READ_FAIL_LOG, exc)
            except Exception:  # noqa: BLE001
                pass
    return out


def mark_processed(
    data: dict,
    key: str,
    aweme_id: str,
    *,
    cfg=None,
    path: str | Path | None = None,
    today: str | None = None,
    now: float | None = None,
    result: str = "",
) -> bool:
    """把一个作品记成"今天已处理"并**立刻落盘**（每个作品处理完就写一次，中途停止不丢状态）。

    返回 True = 状态文件写成功。
    """
    rec = ensure_entry(data, key, today or today_str(now))
    aid = str(aweme_id or "").strip()
    if aid and aid not in rec["processed"]:
        rec["processed"].append(aid)
    rec["last_check_ts"] = float(now if now is not None else time.time())
    if result:
        rec["last_result"] = str(result)
    return save_state(data, cfg=cfg, path=path)


def mark_old(
    data: dict,
    key: str,
    aweme_id: str,
    *,
    cfg=None,
    path: str | Path | None = None,
    today: str | None = None,
    now: float | None = None,
    time_text: str = "",
) -> bool:
    """把一个作品记成"今天已经确认过不是今天发的"（下一轮不再进它，省一次进入）。"""
    rec = ensure_entry(data, key, today or today_str(now))
    aid = str(aweme_id or "").strip()
    if aid and aid not in rec["old"]:
        rec["old"].append(aid)
    rec["last_check_ts"] = float(now if now is not None else time.time())
    if time_text:
        rec["last_result"] = f"不是今天：{clean_time_text(time_text)}"
    return save_state(data, cfg=cfg, path=path)


def touch_check(
    data: dict,
    key: str,
    *,
    cfg=None,
    path: str | Path | None = None,
    today: str | None = None,
    now: float | None = None,
    result: str = "",
) -> bool:
    """记一次"本轮检查过了"（last_check_ts + last_result），**不影响 processed**。"""
    rec = ensure_entry(data, key, today or today_str(now))
    rec["last_check_ts"] = float(now if now is not None else time.time())
    if result:
        rec["last_result"] = str(result)
    return save_state(data, cfg=cfg, path=path)


# ============================================================
#  三、挑选"今天的新作品"（纯函数）
# ============================================================
@dataclass
class WorkItem:
    """主页列表里的一条作品（只带"列表上能读到"的信息）。"""

    aweme_id: str
    url: str = ""
    title: str = ""
    author: str = ""
    kind: str = "video"
    pinned: bool = False
    time_text: str = ""
    index: int = 0            # 主页列表从上到下的第几条（1 开始）

    def describe(self) -> str:
        tag = "图文" if self.kind == "note" else "视频"
        return f"[{self.aweme_id}] {tag}{'（置顶）' if self.pinned else ''} {self.title or ''}".strip()


def to_work_item(raw: dict, index: int) -> WorkItem:
    """把 feed.scan_profile_works 返回的原始 dict 变成 WorkItem。"""
    aid = str((raw or {}).get("aweme_id") or "")
    kind = str((raw or {}).get("kind") or "video")
    url = str((raw or {}).get("url") or (f"https://www.douyin.com/{kind}/{aid}" if aid else ""))
    return WorkItem(
        aweme_id=aid,
        url=url,
        title=str((raw or {}).get("title") or ""),
        kind=kind,
        pinned=bool((raw or {}).get("pinned")),
        time_text=clean_time_text((raw or {}).get("time_text")),
        index=int(index),
    )


def works_from_scan(raw_works: list, start_index: int = 1) -> list[WorkItem]:
    """扫描结果 → WorkItem 列表（保持"从上到下"的顺序，序号从 start_index 开始）。"""
    out: list[WorkItem] = []
    for i, raw in enumerate(raw_works or [], start=int(start_index)):
        if not isinstance(raw, dict):
            continue
        item = to_work_item(raw, i)
        if item.aweme_id:
            out.append(item)
    return out


@dataclass
class WorkSplit:
    """把一个目标主页扫到的作品分成四类（去重 + 时间文案判定都在这里）。"""

    today: list[WorkItem] = field(default_factory=list)      # 今天的**新**作品（要做的）
    already: list[WorkItem] = field(default_factory=list)    # 今天已经处理过（去重跳过）
    not_today: list[WorkItem] = field(default_factory=list)  # 明确不是今天（不做）
    unknown: list[WorkItem] = field(default_factory=list)    # 时间文案读不出来（要进作品页读）


def classify_works(
    works: list[WorkItem],
    processed: list | set | tuple = (),
    old: list | set | tuple = (),
    today: date | None = None,
) -> WorkSplit:
    """按【时间文案 + 新 id 双重判定】把作品分四类。

      · id 在 processed 里 → already（去重：今天做过的，下一轮不再做）；
      · id 在 old 里 → not_today（上一轮已经读过时间、确认不是今天，不再进它）；
      · 时间文案 = 今天（True）→ today（**新**作品，要做推荐+点赞+收藏+评论）；
      · 时间文案 = 不是今天（False）→ not_today；
      · 时间文案读不出来（None）→ unknown（调用方用"推荐的进入方式"点开它读发布时间）。
    """
    done = {str(x) for x in (processed or ())}
    olds = {str(x) for x in (old or ())}
    split = WorkSplit()
    for w in works or []:
        if w.aweme_id in done:
            split.already.append(w)
            continue
        if w.aweme_id in olds:
            split.not_today.append(w)
            continue
        verdict = is_today_text(w.time_text, today)
        if verdict is True:
            split.today.append(w)
        elif verdict is False:
            split.not_today.append(w)
        else:
            split.unknown.append(w)
    return split


def pick_today_new_works(
    works: list[WorkItem] | list[dict],
    processed: list | set | tuple = (),
    today: date | None = None,
) -> list[WorkItem]:
    """★ 单测①③直接用这个：返回"今天发布的 + 今天还没处理过"的作品（从上到下）。

    传进来的可以是 WorkItem 列表，也可以是 feed.scan_profile_works 的原始 dict 列表。
    """
    items: list[WorkItem] = []
    for i, w in enumerate(works or [], 1):
        items.append(w if isinstance(w, WorkItem) else to_work_item(w, i))
    return classify_works(items, processed, (), today).today


# ============================================================
#  四、主循环（浏览器动作全部走 LoopHooks，单测换假钩子）
# ============================================================
@dataclass
class LoopHooks:
    """主循环要用到的"外部动作"。默认全是 None = 单测/干跑模式，**不碰浏览器**。

    真机实现见 `real_hooks()`；单测直接塞假函数。
    """

    now: Callable[[], float] = time.time
    #: 进某个目标的主页（推荐进入方式）；返回可用于点卡片的 page，失败返回 None
    open_profile: Callable[[str], Any] | None = None
    #: 扫主页作品列表 → list[WorkItem]
    scan_works: Callable[[Any], list] | None = None
    #: 把"作者主页标签页"摆回列表状态（复用/重新打开），返回 page
    ensure_profile: Callable[[Any, int], Any] | None = None
    #: 从作者主页点第 nth 张作品卡片（**推荐进入方式**，不是 goto 作品链接）
    click_card: Callable[[Any, WorkItem], bool] | None = None
    #: 读当前作品页的"发布时间"文案 → str（读不出来返回空串）
    read_time_text: Callable[[Any, WorkItem], str] | None = None
    #: ★ v1.0.9：读当前作品页**左下角作者信息行**的原文（`@昵称 · 14小时前`）→ str
    read_author_row: Callable[[Any, WorkItem], str] | None = None
    #: 对新作品做 推荐→点赞→收藏→评论；返回 {"recommend":..., "like":..., "collect":..., "comment":...}
    do_work: Callable[[Any, WorkItem, str], dict] | None = None
    #: 回大厅 → 进推荐页浏览（时间=现有设置，每 30 秒滑一个、不互动、可中断）
    browse: Callable[[], None] | None = None
    #: 可中断等待（错误太多时休息用）
    sleep: Callable[[float], None] | None = None
    #: ★ v1.0.7：新目标的页面**已经就绪**（主页/作品列表定位到了）→ 关掉旧目标的标签；
    #:   参数 ready=False 表示"新目标没取到作品，也把旧标签收掉"。**绝不关窗**。
    commit_switch: Callable[[bool], Any] | None = None
    #: ★ v1.0.11：存活判定（返回 True = 页面/浏览器还能用）。**优先于任何求值**。
    #:   没给（单测/干跑）→ 当"一直活着"，行为与 v1.0.10 完全一致。
    #:   ★ v1.0.12：也接受 `(ok, reason, info_dict)` 三元组 —— 真机实现会多给出
    #:   "浏览器死 / 页面无响应 / 标签页换了"这些细节（节流等待要看它）。
    alive: Callable[[], Any] | None = None
    #: ★ v1.0.11：`alive()` 返回 False 时的**原因**（写进恢复日志，排查用）。
    alive_why: Callable[[], str] | None = None
    #: ★ v1.0.12：窗口状态复核（每次新开标签/进主页/切目标之后调一次 `focus.enforce_minimized`）。
    enforce_minimized: Callable[[str], Any] | None = None
    #: ★ v1.0.11：重新走一遍打开流程（窗口池 + 登录态 + 重新进目标主页）；
    #:   返回 True = 已经恢复。没给 → 发现死了就干净结束（不重开）。
    reopen: Callable[[], bool] | None = None
    #: ★ v1.0.11：恢复用的有界状态机（单测塞一个**假时钟**的 Recovery 进来）。
    recovery: Any = None
    #: ★ v1.0.12：重开成功之后"从零开始算"（清掉连续失败计数 / 记录新会话）。
    liveness_reset: Callable[[], Any] | None = None
    #: ★ v1.0.11：长循环运行期间"不要被批处理关窗"的显式信号（有就调用一次）。
    protect: Callable[[], Any] | None = None
    #: ★ v1.0.11：模式结束时解除保护。
    unprotect: Callable[[], Any] | None = None
    #: ★ v1.0.12：存活判定器（`liveness.Liveness`）—— 看门狗靠它判断"连接还在但探测失败多久"。
    liveness: Any = None
    #: ★ v1.0.12：跨线程只读的判定快照（看门狗读 `fail_seconds`）。
    liveness_box: Any = None

    # ---------------- ★ v1.0.14：合并「养号监测」+ 三处修复 ----------------
    #: ★ 目标作品之间：切到**下一个作品**（真机 = 播放器右侧上下箭头 / ArrowDown）。
    #:   `verify=True` 时**必须校验作品 id 变了**（没变要重试一次并记录）；
    #:   返回 {"before","after","changed","retried","how"}（单测直接断言这里）。
    advance_to_next_work: Callable[..., Any] | None = None
    #: 作品之间的"推荐页浏览"里**两滑之间**的可中断等待（真机 = sleep_interruptible）。
    between_works_pause: Callable[[float, Any], Any] | None = None
    #: ★ v1.0.14：**当前作品 id**（读播放器现在放的是哪一条）—— 切作品前的"切换前 id"取它，
    #:   这样"切完 id 变了没有"的校验用的都是**现场值**（不是循环里记的旧 id）。
    current_work_id: Callable[[], str] | None = None
    #: ★ 一轮结束：**先回推荐页并校验不是「精选」**（返回落地 url；失败返回空串/原 url）。
    back_to_recommend: Callable[..., Any] | None = None
    #: ★ 一轮结束 / 作品之间的推荐页浏览（真机 = runner._wait_recommend，返回**滑动次数**）。
    #:   签名 `(seconds) -> int | None`；不给就退回复用 `browse`。
    browse_recommend: Callable[..., Any] | None = None
    #: ★ v1.0.14：主循环开头算好的"这一次推荐页浏览多少秒"（真机 `_browse()` 读它，
    #:   保证日志里的分钟数 = 真正浏览的时长）。
    browse_seconds: float | None = None
    # ---------------- ★ v1.0.18：推荐模式的标签页生命周期（用户点名） ----------------
    #: ★ v1.0.18：**作品做完 → 先关作者主页标签**（返回 `{"before":关前标签数,"after":关后标签数,
    #:   "closed":关掉几个}`）。**绝不关**：验证码标签 / 正在使用的推荐页标签 / 登录窗口。
    #:   给了它 → 主循环启用新顺序「关作者主页 → 回推荐页浏览 → 重新开作者主页 → 下一个作品」；
    #:   没给（老单测/干跑）→ 完全保持 v1.0.17 的顺序（不回归）。
    close_profile_tab: Callable[..., Any] | None = None
    #: ★ v1.0.18：浏览结束 → **重新打开作者主页**（新标签页、仍用推荐进入方式）；
    #:   返回 `(page, prof_state)`（打不开返回 `(None, None)`）。
    #:   `nth`/`total` 只用于日志里的「第 i+1/N 次进入」。
    reopen_profile: Callable[..., Any] | None = None


def _stop_requested(stop_token) -> bool:
    """停止令牌是不是已经请求停止（任何异常都当"没请求"）。"""
    try:
        return bool(stop_token is not None and stop_token.stopped)
    except Exception:  # noqa: BLE001
        return False


def _unset_stop(stop_token) -> None:
    """★ v1.0.14：把**假钩子**在浏览里留下的"停止"标记清掉（真机 `StopToken` 没有可写属性）。

    为什么需要：真机的推荐页浏览是"可中断"的 —— 用户点「停止运行」时 `sleep_interruptible`
    会**抛 RunAborted**（那是真的停止，异常一路抛出去）；而单测/干跑里假钩子只是把
    `stopped` 置位来"模拟到点了"，那不该让后面的"切下一个作品 / 下一个作品"整段消失。
    真机 `StopToken.stopped` 是只读 property → 赋值会抛 AttributeError → 这里吞掉，行为不变。
    """
    try:
        stop_token.stopped = False
    except Exception:  # noqa: BLE001
        pass


def _check_stop(stop_token) -> None:
    """让停止令牌自己抛 RunAborted（和其它流程一致：秒停）。"""
    if stop_token is not None:
        stop_token.check()


def _fmt_minutes(minutes: float) -> str:
    """分钟数显示：30.0 → "30"，0.5 → "0.5"。"""
    try:
        v = float(minutes or 0)
    except (TypeError, ValueError):
        return "0"
    return str(int(v)) if abs(v - int(v)) < 1e-9 else f"{v:g}"


def _result_word(res: Any) -> str:
    """把一个动作结果压成一行短词（日志"点赞=成功/失败…"用）。"""
    if res is None:
        return "未做"
    if isinstance(res, dict):
        ok = res.get("ok")
        if ok is True:
            return "成功"
        if ok is False:
            return "失败"
        return str(res.get("text") or "未做")
    ok = getattr(res, "ok", None)
    if ok is True:
        return "成功"
    if ok is False:
        return f"失败（{getattr(res, 'detail', '') or '未说明'}）"
    return "未做"


def should_skip_recommended(video, aweme_id: str, logger) -> bool:
    """★ v1.0.20（本次②）：**这条作品是不是已经"推荐过"了**（是 → 整个作品跳过）。

    用户口径（逐字）：
      「遇到推荐过的作品不会跳过，还是继续操作导致**推荐被取消**。」
      「作品**左下角作者的昵称会有"已推荐"的记录**」+「是**昵称的上面那一行**」。

    为什么必须在**按 P 之前**判：P 是**开关** —— 已经推荐过的作品再按一下 = **取消推荐**。

    判定全部交给 `video.skip_for_recommended()`（探测 + 判定 + 打用户点名的那行日志）。
    **探测失败 / 读不到 → 返回 False（按未推荐处理，照常做四连）**，绝不误判跳过；
    任何异常都只记 debug（只有「停止运行」照原样上抛）。
    """
    try:
        probe = getattr(video, "skip_for_recommended", None)
        if not callable(probe):
            return False
        return bool(probe(aweme_id))
    except Exception as exc:  # noqa: BLE001
        if _is_abort(exc):
            raise
        try:
            logger.debug("「已推荐」探测出错（按未推荐处理，照常做四连）：%s", exc)
        except Exception:  # noqa: BLE001
            pass
        return False


def _enforce_mode_minimized(session, cfg, logger, *, reason: str, suppress: bool = False) -> bool:
    """★ v1.0.14：长循环模式里的「窗口状态复核」**共用实现**（单一入口，单测按字符串断言）。

    用户口径：全程最小化不弹窗（除验证码）—— 每次可能影响窗口状态的操作之后都复核一次，
    复核完还是最小化。任何异常都吞掉（复核失败绝不能影响任务）。

    ★ v1.0.19（本次）④：多一个 `suppress=True` —— **新开标签 / 进主页这一段**用它：
      Chrome 新开标签会把窗口抬成 `normal`，如果不关掉"用户手动激活"检测，
      `enforce_minimized` 就会把这次 normal **误判成你点了窗口** →
      进 manual_override → 挪到屏幕内 + 置前 = 你看到的"检测时每次都弹窗"。
      `suppress=True` 期间一律跳过检测，复核完照样按回最小化（零弹窗）。
    """
    try:
        from . import focus as _focus

        if not suppress:
            return bool(_focus.enforce_minimized(session, cfg, logger, reason=reason))
        prev = bool(_focus.suppress_active())
        _focus.suppress_detect(True)
        try:
            return bool(_focus.enforce_minimized(session, cfg, logger, reason=reason))
        finally:
            _focus.suppress_detect(prev)
    except Exception as exc:  # noqa: BLE001
        try:
            logger.debug("窗口状态复核失败（忽略）：%s", exc)
        except Exception:  # noqa: BLE001
            pass
        return False


def new_works_check_count(cfg) -> int:
    """★ v1.0.19（本次）③：**一次检测 N 个作品**（`actions.new_works_check_count`）。

    优先级（老配置行为不丢）：
      ① YAML 里**真的写了** `actions.new_works_check_count`（`new_works_check_count_explicit`）
         → 用它（夹在 1~10）；
      ② 没写过 → 回退老那套 `new_works_scan_count(cfg)`（= 每个目标 N 条作品 / 默认 3）。
    返回值永远 >= 1。
    """
    acts = getattr(cfg, "actions", cfg)
    try:
        explicit = bool(getattr(acts, "new_works_check_count_explicit", False))
    except Exception:  # noqa: BLE001
        explicit = False
    if not explicit:
        return max(1, int(new_works_scan_count(cfg)))
    fn = getattr(acts, "new_works_check_count_value", None)
    if callable(fn):
        try:
            return max(1, min(10, int(fn() or 1)))
        except Exception:  # noqa: BLE001
            return 1
    try:
        return max(1, min(10, int(getattr(acts, "new_works_check_count", 1) or 1)))
    except (TypeError, ValueError):
        return 1


def _url_is_jingxuan(url: Any) -> bool:
    """★ v1.0.14：落地 url 是不是「精选」页（用户报的"停在精选不动了"就是它）。"""
    try:
        return JINGXUAN_TEXT in str(url or "")
    except Exception:  # noqa: BLE001
        return False


#: ★ v1.0.18：推荐页地址的特征（`https://www.douyin.com/?recommend=1`）
HOME_RECOMMEND_URL_MARK = "recommend=1"


def _recommend_page_url_ok(url: Any) -> bool:
    """★ v1.0.18：这一页能不能当**推荐页标签**用（首页 / 已经在推荐页 = 能用）。

      · 空地址 / 不是抖音 → False；
      · **搜索结果页**（`/search/...`）→ False（那是搜索页，不能拿它当推荐页）；
      · 明确的首页根地址（`https://www.douyin.com/`、带或不带 `?recommend=1`）→ True；
      · 其它抖音地址（个人主页 / 作品页 / 「精选」）→ False。
    """
    cur = str(url or "").strip()
    if not cur or "douyin.com" not in cur:
        return False
    if "/search/" in cur:
        return False
    try:
        path = cur.split("://", 1)[-1].split("/", 1)
        rest = path[1] if len(path) > 1 else ""
    except Exception:  # noqa: BLE001
        return False
    rest = rest.split("#")[0]
    if rest.split("?", 1)[0].strip("/") != "":
        # 还有路径段（/user/… /video/… /jingxuan …）→ 不算推荐页
        return False
    if JINGXUAN_TEXT in cur:
        return False
    return True


def _browse_recommend_once(cfg, logger, hk: LoopHooks, stop_token, secs: float,
                           *, prefer_legacy: bool = False) -> int:
    """在推荐页浏览 secs 秒（每 30 秒滑一个）→ 返回**实际滑动次数**。

    ★ v1.0.14：作品之间与"一轮结束"两条路**共用**这一段（不再各写一份）。
    钩子的优先级：
      · `prefer_legacy=True`（**作品之间**那一段）→ 先用老的 `browse` 钩子
        （v1.0.13 及以前的"作品之间回推荐页浏览"就是它；老单测/干跑的假钩子挂在这里）；
      · 否则（**一轮结束**那段）→ 先用 `browse_recommend`（新的、能拿到滑动次数）。
    两个都没有（干跑）→ 真等待：每 recommend_scroll_seconds 秒一个（可中断）。
    """
    order = (("browse", hk.browse), ("browse_recommend", hk.browse_recommend)) if prefer_legacy \
        else (("browse_recommend", hk.browse_recommend), ("browse", hk.browse))
    for name, fn in order:
        if fn is None:
            continue
        if name == "browse_recommend":
            got = fn(float(secs))
            try:
                return max(0, int(got or 0))
            except (TypeError, ValueError):
                return 0
        # 老钩子（只给一个 browse()）→ 兼容：调它，次数按"每 30 秒一次"折算
        fn()
        return max(0, int(float(secs or 0) // max(1.0, _recommend_scroll_seconds(cfg))))
    every = max(1.0, _recommend_scroll_seconds(cfg))
    n = 0
    left = max(0.0, float(secs or 0))
    while left > 0:
        step = min(every, left)
        _pause_between_works(cfg, logger, hk, stop_token, step)
        left -= step
        n += 1
    return n


def _planned_browse_seconds(cfg, hk: LoopHooks) -> float:
    """★ v1.0.14：这一次的推荐页浏览时长（`run_new_works_loop` 开头算好、钩子读它）。

    这样**日志里的分钟数**和**真机 `_browse()` 真正浏览的时长**一定是同一个值。
    """
    try:
        v = getattr(hk, "browse_seconds", None)
        if v is not None:
            return max(1.0, float(v))
    except (TypeError, ValueError):
        pass
    return _browse_seconds(cfg)


def _pause_between_works(cfg, logger, hk: LoopHooks, stop_token, secs: float) -> None:
    """推荐页浏览里"两滑之间"的等待（真机可中断；单测用假函数推进假时钟）。"""
    if hk.between_works_pause is not None:
        hk.between_works_pause(float(secs), stop_token)
        return
    if hk.sleep is not None:
        hk.sleep(float(secs))


def browse_between_works(
    cfg, logger, hk: LoopHooks, stop_token, *, work_index: int = 1, total: int = 1,
    wait_deadline=None, now_fn=None, next_hint: str = "",
) -> int:
    """★ v1.0.14（缺陷①）：一个作品的四连做完之后 → **回推荐页浏览** → 再进下一个作品。

    用户口径（逐字）：
      「作品之间：**回推荐页浏览**（`actions` 里那个"推荐页浏览时长"，每 30 秒滑一个、
        不互动、可中断）→ 再进入下一个作品」。
    浏览时长就是现有设置（`actions.gap_*`，`_browse_seconds()`）；
    每 30 秒滑一个（`actions.recommend_scroll_seconds`，`_recommend_scroll_seconds()`）。

    返回实际滑动次数。日志成对出现（单测直接断言这两行）：
      `【作品 i/N】完成 → 回推荐页浏览 X 分钟（每 30 秒滑一个）…`
      `推荐页浏览结束（滑了 N 次）→ …`
    """
    secs = _planned_browse_seconds(cfg, hk)
    every = max(1.0, _recommend_scroll_seconds(cfg))
    logger.info(WORK_DONE_BROWSE_LOG, int(work_index), int(total), "作品",
                _fmt_minutes(secs / 60.0))
    slides = 0
    try:
        # ★ v1.0.14：这一段（**作品之间**）优先用老的 `browse` 钩子（v1.0.13 行为一致）
        slides = _browse_recommend_once(cfg, logger, hk, stop_token, secs, prefer_legacy=True)
    except Exception as exc:  # noqa: BLE001
        if _is_abort(exc):
            raise
        # ★ v1.0.11 沿用：页面/浏览器已经关掉 → 当成"这一轮浏览就此结束"，交给存活判定去重开
        from .alive import is_page_gone

        if is_page_gone(exc):
            logger.debug("%s：%s", PAGE_GONE_DEBUG_SKIP, exc)
        else:
            logger.warning("作品之间回推荐页浏览出错（继续下一个作品）：%s", exc)
    if slides <= 0 and not _stop_requested(stop_token):
        # 兜底：钩子没返回次数（老钩子）→ 至少按"每 30 秒滑一个"算一次，
        #   保证日志里"滑了 N 次"不会是 0（用户要求能核对）。
        slides = max(1, int(float(secs or 0) // every))
    logger.info(WORK_BROWSE_END_LOG, slides, next_hint or WORK_BROWSE_NEXT_LOG)
    return slides


def _profile_tab_alive(prof_state) -> bool:
    """★ v1.0.18：`prof_state["profile_page"]` 里那个作者主页标签**现在还在不在**。

    用于"一个目标做完了要不要再收一次尾巴"：已经关掉（或从来没开）→ 不再关，
    免得打出一行"关闭前 N 个 → 关闭后 N 个"的误导日志。任何异常都当"不在"。
    """
    try:
        pg = (prof_state or {}).get("profile_page")
    except Exception:  # noqa: BLE001
        return False
    try:
        return pg is not None and not pg.is_closed()
    except Exception:  # noqa: BLE001
        return False


def close_profile_tab_after_work(
    cfg, logger, hk: LoopHooks, stop_token, *, work_index: int = 1, total: int = 1,
) -> dict:
    """★ v1.0.18：**一个作品做完 → 先关掉【作者主页】标签页**（用户点名的新顺序第一步）。

    用户原话：
      「现在操作账号对目标账号的第一个作品工作完成得很顺利，但是返回推荐页面浏览大厅这里，
        是**在这个窗口的第一个页面**返回的。我要的是应该**先关闭作者的这个页面**，
        然后**再进入推荐**，之后**再进作者的页面**，然后**循环**。」

    口径：
      · **只关"作者主页标签 + 这个作品产生的临时标签"**，窗口保留（绝不关窗）；
      · **绝不误关**：验证码所在标签 / 正在使用的推荐页标签 / 登录窗口 / 当前工作页
        （真机关标签统一走 `tabswitch.close_pages()` 的保护逻辑）；
      · 关不掉（异常）→ 只记一行日志，**继续流程，不抛异常**；
      · 日志（用户点名，关闭前/后各几个标签）：
        `【作品 i/N】完成 → 关闭作者主页标签（关闭前 N 个标签 → 关闭后 M 个）`
      · 任何时刻标签数 ≤ `tabswitch.MAX_TABS`（`enforce_tab_limit`）。

    返回 `{"before": 关前标签数, "after": 关后标签数, "closed": 关掉几个}`（单测直接断言）。
    """
    ev = {"before": 0, "after": 0, "closed": 0}
    if hk.close_profile_tab is None:
        # 老流程（v1.0.17 及以前的行为）：不关标签，交给 browse + switch_to_next_work
        return ev
    try:
        got = hk.close_profile_tab()
    except Exception as exc:  # noqa: BLE001 - 关不掉也绝不打断流程
        if _is_abort(exc):
            raise
        logger.warning(CLOSE_PROFILE_FAIL_LOG, exc)
        return ev
    if isinstance(got, dict):
        ev.update({k: int(got.get(k) or 0) for k in ("before", "after", "closed")})
    logger.info(CLOSE_PROFILE_LOG, int(work_index), int(total), ev["before"], ev["after"])
    return ev


def reopen_profile_for_next_work(
    cfg, logger, hk: LoopHooks, stop_token, *, nth: int = 1, total: int = 1,
):
    """★ v1.0.18：**推荐页浏览结束 → 重新打开【作者主页】标签页**（新标签、推荐进入方式）。

    用户原话见 `close_profile_tab_after_work`：关作者主页 → 回推荐页浏览 → **再进作者的页面** → 循环。

    口径：
      · 打开方式**一个字都不变**（推荐进入方式：搜索 → 作者主页 / 已知主页链接直接用）；
      · 日志：`推荐页浏览结束 → 重新打开作者主页（第 %d 次进入）`；随后由
        `_process_one_work` 打 `【作品 i+1/N】从作者主页点开作品卡片：<id>`；
      · **作者主页 URL 已知就直接用**（省掉一次搜索），未知 → 退回常规进入流程；
      · 打不开（返回 None）→ 记一行日志，返回 `(None, None)`（调用方本轮不再往下做）。

    返回 `(page, prof_state)`。
    """
    if hk.reopen_profile is None:
        return None, None
    # ★ 用户点名的日志：**推荐页浏览结束 → 重新打开作者主页（第 i+1 次进入）**
    #   （放在这里而不是真机钩子里 —— 单测用假钩子时这一行也必须出现、且顺序可断言）
    logger.info(REOPEN_PROFILE_LOG, int(nth))
    try:
        got = hk.reopen_profile(int(nth), int(total))
    except Exception as exc:  # noqa: BLE001
        if _is_abort(exc):
            raise
        logger.warning(REOPEN_PROFILE_DEAD_LOG + "：%s", exc)
        return None, None
    if got is None:
        logger.warning(REOPEN_PROFILE_DEAD_LOG)
        return None, None
    if isinstance(got, tuple):
        page = got[0] if len(got) > 0 else None
        st = got[1] if len(got) > 1 else None
        return page, (st if isinstance(st, dict) else {})
    return got, {}


def log_card_click(logger, work: Any, i: int, total: int) -> None:
    """★ v1.0.18：**从作者主页点开作品卡片**这一行点名日志（推荐进入方式，绝不 goto 作品链接）。

    `【作品 i/N】从作者主页点开作品卡片：<id>`
    """
    try:
        aid = str(getattr(work, "aweme_id", "") or (work or {}).get("aweme_id") or "")
    except Exception:  # noqa: BLE001
        aid = ""
    logger.info("【作品 %d/%d】从作者主页点开作品卡片：%s", int(i), int(total), aid or "（未知 id）")


def loop_back_to_recommend(cfg, logger, hk: LoopHooks, stop_token, *, round_no: int = 1) -> int:
    """★ v1.0.14（缺陷②）：一轮巡查结束 → **先回推荐页（并校验不是「精选」）** → 再浏览 → 再检测。

    用户口径（逐字）：
      「一轮结束后**必须回到推荐页**（`?recommend=1`）：先 `goto` 推荐页，**校验落地不是 `/jingxuan`**
        （被 302 到 `/jingxuan` 就再点/导航回推荐页并复核 url 与页面特征），
        日志写明 `已回到推荐页（url=…，非精选）`；然后按设置时长浏览 → 再进入下一轮检测。」

    返回实际滑动次数。调用顺序（单测按日志序列断言）：
      回推荐页 → `已回到推荐页（url=…，非精选）` → `按设置时长浏览…` → `推荐页浏览结束… → 进入下一轮检测`
    """
    logger.info(LOOP_BACK_LOG, int(round_no))
    url = ""
    if hk.back_to_recommend is not None:
        try:
            url = str(hk.back_to_recommend() or "")
        except Exception as exc:  # noqa: BLE001
            if _is_abort(exc):
                raise
            logger.warning("回推荐页出错（继续按推荐页浏览）：%s", exc)
            url = ""
    if _url_is_jingxuan(url):
        # 兜底复核（钩子自己没纠正过来 → 这里再走一次并复核）
        logger.warning(LOOP_BACK_JINGXUAN_LOG, url[:110])
        try:
            url = str(hk.back_to_recommend() or "") if hk.back_to_recommend is not None else url
        except Exception as exc:  # noqa: BLE001
            logger.debug("二次回推荐页失败（忽略）：%s", exc)
        if _url_is_jingxuan(url):
            logger.warning(LOOP_BACK_JINGXUAN_FAIL_LOG, url[:110])
    logger.info(LOOP_BACK_OK_LOG, (url or "（没拿到 url，按推荐页继续）")[:110])
    if _stop_requested(stop_token):
        logger.info(WORK_BROWSE_END_LOG, 0, WORK_BROWSE_LOOP_LOG)
        return 0
    secs = _planned_browse_seconds(cfg, hk)
    logger.info(LOOP_BACK_BROWSE_LOG, _fmt_minutes(secs / 60.0))
    slides = 0
    try:
        slides = _browse_recommend_once(cfg, logger, hk, stop_token, secs)
    except Exception as exc:  # noqa: BLE001
        if _is_abort(exc):
            raise
        from .alive import is_page_gone

        if is_page_gone(exc):
            logger.debug("%s：%s", PAGE_GONE_DEBUG_SKIP, exc)
        else:
            logger.warning("回推荐页浏览出错（继续下一轮检测）：%s", exc)
    if slides <= 0 and not _stop_requested(stop_token):
        slides = max(1, int(float(secs or 0) // max(1.0, _recommend_scroll_seconds(cfg))))
    logger.info(LOOP_BACK_BROWSE_END_LOG, slides)
    return slides


def switch_to_next_work(cfg, logger, hk: LoopHooks, stop_token, *, nth: int = 1,
                        before_id: str = "", enforce=None) -> dict:
    """★ v1.0.14（缺陷④）：**目标作品之间**用播放器右侧的上下箭头每 30 秒切到下一个作品。

    用户口径（逐字）：
      「在**目标账号作品**之间浏览时：用播放器**右侧的上下箭头按钮**（真机 dump 校准：
        `data-e2e`/class/aria；也可能是 `ArrowUp`/`ArrowDown` 键）**每 30 秒切换到下一个作品**；
        切换后**必须校验**作品 id 变了（并确认仍属于该目标/或说明语义）。」

    日志（用户点名 + 兜底按键）：
      `目标作品浏览：点右侧下箭头切到下一个作品（第 N 次，30 秒到）`
      `已切换到作品 <id>` / `按下 ArrowDown（右侧下箭头兜底…）`
    返回证据 dict：`{"before","after","changed","retried","how"}`（**没变 → 重试一次并记录**）。
    """
    every = max(1.0, _recommend_scroll_seconds(cfg))
    logger.info("目标作品之间浏览：先等 %.0f 秒（30 秒一个），再用播放器右侧下箭头切下一个作品…", every)
    _pause_between_works(cfg, logger, hk, stop_token, every)
    # ★ v1.0.12 沿用：切作品之后也复核一次窗口状态（不许弹出来）
    if enforce is not None:
        try:
            enforce("目标作品之间切下一个作品后")
        except Exception:  # noqa: BLE001
            pass
    ev = {"before": str(before_id or ""), "after": "", "changed": False, "retried": False, "how": ""}
    # ★ v1.0.14：「切换前 id」优先取**现场值**（播放器现在放的是哪一条）——
    #   循环里记的 `before_id` 只是兜底（读不出来时才用它）。
    if hk.current_work_id is not None:
        try:
            live_before = str(hk.current_work_id() or "")
            if live_before:
                ev["before"] = live_before
        except Exception:  # noqa: BLE001
            pass
    logger.info(ARROW_SWITCH_LOG, int(nth))
    if hk.advance_to_next_work is None:
        # 单测/干跑：没给"切作品"的钩子 → 只留下"该切了"的日志与证据
        return ev
    got = hk.advance_to_next_work(verify=False, nth=int(nth))
    info = got if isinstance(got, dict) else {"after": got}
    after = str((info or {}).get("after") or "")
    how = str((info or {}).get("how") or "")
    ev["how"] = how
    # ★ 用户口径：「切换后**必须校验作品 id 变了**」—— id 读不出来（空）/ 没变 → **都算没切成功**
    #   → 重试一次（再点一次右侧下箭头）并记录。
    if after and after != ev["before"]:
        ev["after"] = after
        ev["changed"] = True
        # ★ 日志：切到的新作品 id（用户要求"含切换前后作品 id"）
        logger.info("已切换到作品 %s（切换前 %s；方式=%s）", after,
                    ev["before"] or "（读不出）", how or "右侧下箭头")
    else:
        logger.info(ARROW_RETRY_LOG, ev["before"] or after or "（读不出）")
        got2 = hk.advance_to_next_work(verify=True, nth=int(nth) + 1)
        info2 = got2 if isinstance(got2, dict) else {"after": got2}
        after2 = str((info2 or {}).get("after") or "")
        ev["retried"] = True
        ev["after"] = after2
        ev["changed"] = bool(after2 and after2 != ev["before"])
        ev["how"] = str((info2 or {}).get("how") or how)
        if ev["changed"]:
            logger.info("已切换到作品 %s（重试一次后成功；切换前 %s）", after2, ev["before"])
        else:
            logger.info(ARROW_FAIL_LOG, after2 or ev["before"] or "（读不出）")
    return ev


def mark_action_done(
    state: dict, key: str, aweme_id: str, out: dict, *, cfg=None, path=None,
    now=None, today: str | None = None, result: str = "",
) -> bool:
    """★ v1.0.14：「这个作品处理完了」**一次落盘**写清两件事：

      ① `processed` 里记上 id（第一道去重）；
      ② `four_done[id]` 记下**四连各步的成败**（推荐/点赞/收藏/评论，合并后的养号监测口径）。

    为什么合成一次写：用户要求"每个作品处理完**立刻落盘**"，一次写盘比两次更安全
    （中途被停止也不会出现"记了 processed 但没记四连"的半截状态）。
    """
    row: dict = {}
    for kind, _cn in FOUR_ACTIONS:
        res = (out or {}).get(kind)
        if isinstance(res, dict):
            row[kind] = bool(res.get("ok"))
        else:
            row[kind] = bool(getattr(res, "ok", False)) if res is not None else False
    row["at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ok = False
    try:
        rec = ensure_entry(state, key, today or today_str(now() if callable(now) else None))
        if str(aweme_id) not in (rec.get("processed") or []):
            rec.setdefault("processed", []).append(str(aweme_id))
        rec.setdefault("four_done", {})[str(aweme_id)] = row
        ok = bool(save_state(state, cfg=cfg, path=path))
    except Exception:  # noqa: BLE001
        ok = False
    # 顺带把"四连各步"也写进状态（`mark_processed` 的 result 文案沿用同样的口径）
    try:
        if result:
            rec = ensure_entry(state, key, today or today_str(now() if callable(now) else None))
            rec["last_result"] = str(result)
            rec["last_update"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    except Exception:  # noqa: BLE001
        pass
    return ok


def mark_four_done(state: dict, key: str, aweme_id: str, out: dict, *, cfg=None, path=None,
                   now=None) -> None:
    """★ v1.0.14：把"四连各步的结果"立刻落盘（用户要求**每个作品处理完立刻落盘**）。"""
    row: dict = {}
    for kind, _cn in FOUR_ACTIONS:
        res = (out or {}).get(kind)
        if isinstance(res, dict):
            row[kind] = bool(res.get("ok"))
        else:
            row[kind] = bool(getattr(res, "ok", False)) if res is not None else False
    row["at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        rec = ensure_entry(state, key, today_str(now() if callable(now) else None))
        four = rec.setdefault("four_done", {})
        four[str(aweme_id)] = row
        save_state(state, cfg=cfg, path=path)
    except Exception:  # noqa: BLE001
        pass


def recommend_page_url(page) -> str:
    """读当前页 url（读不出来 → 空串）。"""
    try:
        return str(getattr(page, "url", "") or "")
    except Exception:  # noqa: BLE001
        return ""


def back_to_recommend_real(page, cfg, logger, humanizer, *, stop_token=None, attempts: int = 3) -> str:
    """★ v1.0.14（缺陷②）：回到推荐页（`?recommend=1`）并**校验落地不是 `/jingxuan`**。

    用户口径（逐字）：
      「先 `goto https://www.douyin.com/?recommend=1`，**校验落地不是 `/jingxuan`**；
        若被 302 到 `/jingxuan`，再点/导航回推荐页并复核 URL 与页面特征；
        日志写明 `已回到推荐页（url=…，非精选）`。」

    返回落地 url（拿不到 → 空串）。真机日志里逐条可核对：
      `落到了「精选」(…) → 按用户口径纠正回推荐页（?recommend=1）…`
      `已从「精选」纠正回推荐页（url=…，非精选）`

    ★ v1.0.14 第 3 次真机校准（**踩到的坑，写下来别再犯**）：
      这一页当时**停在目标作者主页**（`/user/…`）。`runner.open_lobby_recommend` 只在
      "url 里没有 douyin.com" 时才 goto，其它情况直接去找页面上的「推荐」按钮 ——
      作者主页上**没有**那个按钮，于是它什么也没点，url 还是 `/user/…`，
      旧实现却把"不是精选"当成了"已回到推荐页"（日志会写出一条**假证据**）。
      现在改成：**每一轮都先 goto 首页推荐地址**（除非已经站在 `douyin.com/` 首页上），
      再复核；复核时要求 url 是**首页**（最多带个 `?...`），"不是精选"不再是充分条件。
    """
    from . import runner as runner_mod

    home = "https://www.douyin.com/?recommend=1"

    def _snapshot() -> str:
        return recommend_page_url(page)

    def _on_home(u: str) -> bool:
        """url 是不是"抖音首页"（**只能是 `/` 或 `/?…`**）—— `/user/…`、`/jingxuan` 都不算。"""
        s = str(u or "")
        if not s.startswith("http") or "douyin.com" not in s:
            return False
        rest = s.split("douyin.com", 1)[-1]
        return rest.startswith("/?") or rest in ("/", "")

    url = _snapshot()
    for _attempt in range(max(1, int(attempts))):
        if _on_home(url) and not _url_is_jingxuan(url):
            break
        if _url_is_jingxuan(url):
            logger.warning(LOOP_BACK_JINGXUAN_LOG, url[:110])
        else:
            logger.info("当前不在推荐页首页（url=%s）→ 先 goto 推荐页地址…", (url or "（空）")[:110])
        try:
            page.goto(home, wait_until="domcontentloaded")
        except Exception as exc:  # noqa: BLE001
            logger.debug("goto 推荐页失败（继续点「推荐」）：%s", exc)
        try:
            humanizer.sleep(1.5, 2.5)
        except Exception:  # noqa: BLE001
            pass
        url = _snapshot()
        if _on_home(url) and not _url_is_jingxuan(url):
            logger.info(LOOP_BACK_JINGXUAN_FIXED_LOG, url[:110])
            break
        if _url_is_jingxuan(url):
            # 再点页面上的「推荐」（左侧导航），点不到就退回 goto（runner 那一套）
            try:
                runner_mod.open_lobby_recommend(page, cfg, logger, humanizer)
            except Exception as exc:  # noqa: BLE001
                logger.debug("点「推荐」失败（忽略）：%s", exc)
            url = _snapshot()
            if _on_home(url) and not _url_is_jingxuan(url):
                logger.info(LOOP_BACK_JINGXUAN_FIXED_LOG, url[:110])
                break
    else:
        logger.warning(LOOP_BACK_JINGXUAN_FAIL_LOG, (url or "（空）")[:110])
    # 最终兜底：**一定要落到首页推荐地址**上（绝不停在精选 / 不停在别人主页）
    if not _on_home(url) or _url_is_jingxuan(url):
        try:
            page.goto(home, wait_until="domcontentloaded")
            try:
                humanizer.sleep(1.5, 2.5)
            except Exception:  # noqa: BLE001
                pass
            url = _snapshot()
            if _on_home(url) and not _url_is_jingxuan(url):
                logger.info(LOOP_BACK_JINGXUAN_FIXED_LOG, url[:110])
        except Exception as exc:  # noqa: BLE001
            logger.debug("兜底 goto 推荐页失败（忽略）：%s", exc)
    if not _on_home(url) or _url_is_jingxuan(url):
        # ★ 绝不写假证据：没真回到推荐页就如实记 WARNING（日志里一眼能看出来）
        logger.warning("回推荐页后 url 仍不是首页推荐地址（url=%s，非精选=%s）→ 如实记录",
                       (url or "（空）")[:110], not _url_is_jingxuan(url))
    try:
        runner_mod.dismiss_popups(page, cfg, logger, stop_token, humanizer)
    except Exception as exc:  # noqa: BLE001
        logger.debug("回推荐页关弹窗失败（忽略）：%s", exc)
    return url


def _next_arrow_selector(info: Any) -> tuple[str, str]:
    """★ v1.0.14：把 `ARROW_JS` 的探测结果变成 `(可点的 css 选择器, 说明)`。

    · 命中真实属性（`video-switch-next-arrow` 等）→ 返回 `[data-e2e="…"]`（**真点它**）；
    · 只按文案/aria 命中 → 返回空选择器（调用方退回**键盘 ArrowDown**，见用户口径）。
    """
    data = info if isinstance(info, dict) else {}
    raw = str(data.get("next") or "")
    how = str(data.get("next_how") or raw or "右侧下箭头")
    if raw.startswith("video-switch") or raw.startswith("video-") or raw.startswith("feed-switch"):
        return f'[data-e2e="{raw}"]', how
    return "", how


def run_new_works_loop(
    cfg,
    logger,
    targets: list,
    *,
    stop_token=None,
    hooks: LoopHooks | None = None,
    state: dict | None = None,
    state_file: str | Path | None = None,
    dry_run: bool = False,
) -> dict:
    """「只盯今天的新作品」主循环（**纯逻辑 + 注入钩子**，单测直接跑这个）。

    流程（用户确认过的口径，逐条对着实现）：

        t0 = now；round = 0
        while True:
          ① 设置了分钟数 且 已运行 >= 分钟数 → 正常结束（日志写明用时与处理过的作品数）
          ② 请求停止 → 立即结束
          ③ 对每个目标（轮流）：
               · 【第 N 轮：检测目标「X」主页…】
               · 用推荐方式进该目标主页 → 扫作品列表（时间文案 + aweme_id）
               · 选出"今天的新作品" = 时间文案属于今天 且 id 不在 processed 里
               · 对每个新作品（列表从上到下）：从主页点它的卡片 → 推荐版式 → 按 P 推荐
                 → 点赞 → 收藏 → 评论 → 成功后把 id 记进 processed 并**立刻落盘**
               · 【本轮目标「X」：今天新作品 N 个（已处理 M 个）】
               · 回大厅 → 进推荐页浏览（时间=现有设置，每 30 秒滑一个、不互动、可中断）
          ④ round += 1 → 【第 N 轮结束（已运行 X 分钟；今天累计处理 Y 个新作品）】

    返回 {"rounds", "processed", "failed", "reason", "minutes", "stopped"}。
    """
    hk = hooks or LoopHooks()
    now_fn = hk.now or time.time
    data = state if state is not None else load_state(cfg, state_file)
    # ★ v1.0.14：旧「养号监测」状态文件读进来（不删不改；读不出来也不报错）
    data = migrate_monitor_state(cfg, logger, data)
    minutes = _new_works_minutes(cfg)
    tgt_list = [t for t in (targets or []) if str(t or "").strip()]
    if not tgt_list:
        logger.error("新作品模式：没有可用的目标账号（先在控制台「目标账号库」里选/加目标）")
        return {"rounds": 0, "processed": 0, "failed": 0, "reason": "没有目标", "minutes": 0.0, "stopped": False}

    t0 = float(now_fn())
    rounds = 0
    total_processed = 0
    total_failed = 0
    consec_fail = 0
    reason = ""
    logger.info(START_LOG, len(tgt_list), _fmt_minutes(minutes))
    # ★ v1.0.14：合并「养号监测」后的统一引擎说明（别名映射的落点是这里）
    logger.info(MERGE_ALIAS_LOG, MERGED_MODE_NAME)
    logger.info(MERGE_NOTE_LOG)
    # ★ v1.0.14：把**这一次的推荐页浏览时长**固定下来（真机 `_browse()` 读它），
    #   保证"日志写的分钟数"和"真正浏览的时长"是同一个数（用户要求能对账）。
    try:
        _browse_plan_secs = _browse_seconds(cfg)
        hk.browse_seconds = float(_browse_plan_secs)
    except Exception:  # noqa: BLE001
        pass

    # ---------- ★ v1.0.11：长循环的存活判定 + 有界恢复 ----------
    from .alive import Recovery

    guard = hk.recovery
    if guard is None:
        guard = Recovery(logger, mode_label=NEW_WORKS_MODE_LABEL, clock=now_fn)
    else:
        try:
            guard.logger = logger
        except Exception:  # noqa: BLE001
            pass

    def _giveup() -> str:
        """连续失败 → **干净结束**（用户点名的总结日志），返回结束原因。"""
        if getattr(guard, "stopped_during_recover", False):
            # 是"我们正在被你停" → 走正常的"收到停止运行"，**不**报"无法恢复浏览器"
            return END_REASON_STOP
        text = guard.giveup_text(
            total_processed, noun=RECOVER_NOUN, minutes=(float(now_fn()) - t0) / 60.0
        )
        try:
            logger.warning(text)
        except Exception:  # noqa: BLE001
            pass
        return END_REASON_RECOVER

    def _recover_or_stop() -> bool:
        """True = 已恢复（继续当前模式）；False = 应该干净结束。

        ★ 有界策略在 `Recovery` + `RestartGovernor` 里：
          "一次尝试"= 重开一次；**距上次 <60 秒 / 10 分钟内已 3 次 → 本次不重开**，
          只记节流/熔断日志并按建议时长等待（指数退避 30s→60s→120s，上限 5 分钟）；
          **累计重开超过 5 次** → `halted=True` → **干净结束**该模式
          （`多次无法稳定保持浏览器 → 已停止「只盯新作品」模式…`，**不算"被停止"**）。
        ★ 已经是"你点了停止运行" → **不做恢复**（真机实测：停止后再重开只会白折腾）。
        """
        if hk.reopen is None or _stop_requested(stop_token):
            guard.exhausted = True
            try:
                guard.stopped_during_recover = bool(_stop_requested(stop_token))
            except Exception:  # noqa: BLE001
                pass
            return False
        while True:
            if guard.recover(hk.reopen, why=str(guard.last_why or "原因未知"), sleep=hk.sleep,
                             where="新作品模式存活判定"):
                # ★ v1.0.12：换到新窗口了 —— 存活判定器/看门狗都从零开始算
                if hk.liveness_reset is not None:
                    try:
                        hk.liveness_reset()
                    except Exception:  # noqa: BLE001
                        pass
                return True
            if getattr(guard, "halted", False) or getattr(guard, "exhausted", False):
                return False
            # ★ v1.0.12：累计重开超过上限（默认 5 次）→ **干净结束**该模式（不算"被停止"）
            gov = getattr(guard, "governor", None)
            if gov is not None and int(getattr(gov, "reopens", 0) or 0) > int(
                    getattr(gov, "halt_after", 5) or 5):
                try:
                    guard.halted = True
                    guard.last_why = (
                        "多次无法稳定保持浏览器（累计重开 %d 次 > 上限 %d 次）"
                        % (int(getattr(gov, "reopens", 0) or 0),
                           int(getattr(gov, "halt_after", 5) or 5))
                    )
                except Exception:  # noqa: BLE001
                    pass
                return False
            # 被节流/熔断挡下来（日志已经记了）→ 按建议时长等待，然后再试一次
            wait = float(getattr(guard, "wait_hint", 0.0) or 0.0)
            if wait <= 0:
                return False
            if hk.sleep is not None:
                hk.sleep(wait)

    def _check_alive() -> bool:
        """★ 判定**优先于**求值：返回 True = 还活着，可以继续。"""
        if hk.alive is None:
            return True
        info: dict = {}
        ok = False
        try:
            got = hk.alive()
            if isinstance(got, tuple):
                ok = bool(got[0])
                info = got[2] if len(got) > 2 and isinstance(got[2], dict) else {}
            else:
                # 老形态（只给布尔）：True = 活着；False = 需要恢复
                ok = bool(got)
        except Exception as exc:  # noqa: BLE001 - 判定本身炸了 → 当"死了"（宁可可恢复）
            guard.last_why = f"存活判定出错：{exc}"
            ok = False
        if ok:
            return True
        # 原因一律**现在就取**（不要沿用上一次的残留，否则日志会写错原因）
        why = str(info.get("reason") or "")
        if not why and hk.alive_why is not None:
            try:
                why = str(hk.alive_why() or "")
            except Exception:  # noqa: BLE001
                why = ""
        guard.last_why = why or "浏览器/页面已关闭（原因未知）"
        if info.get("unresponsive"):
            # ★ v1.0.12：连接还在、只是页面连续无响应 → **先等**（不算死，也不重开整窗）
            try:
                guard.unresponsive_wait = float(info.get("wait") or 0.0)
            except Exception:  # noqa: BLE001
                pass
        if _recover_or_stop():
            return True
        return False

    # ★ 长循环保护：运行期间绝不能被批处理层判定成"目标做完了"而关窗
    if hk.protect is not None:
        try:
            hk.protect()
        except Exception as exc:  # noqa: BLE001
            logger.debug("开启长循环保护失败（忽略）：%s", exc)

    while True:
        # ① 到点 → 正常结束
        elapsed_min = (float(now_fn()) - t0) / 60.0
        if minutes > 0 and elapsed_min >= minutes:
            reason = END_REASON_TIME % _fmt_minutes(minutes)
            break
        # ② 请求停止 → 立即结束（秒停）
        if _stop_requested(stop_token):
            reason = END_REASON_STOP
            break
        # ★ v1.0.11：③ **存活判定优先**（页面死了就先去重开，绝不在死页面上继续求值）
        if not _check_alive():
            reason = _giveup()
            break
        rounds += 1
        for tgt in tgt_list:
            elapsed_min = (float(now_fn()) - t0) / 60.0
            if minutes > 0 and elapsed_min >= minutes:
                reason = END_REASON_TIME % _fmt_minutes(minutes)
                break
            if _stop_requested(stop_token):
                reason = END_REASON_STOP
                break
            # ★ v1.0.11：每个目标开工前再判一次存活（一轮可能跑很久）
            if not _check_alive():
                reason = _giveup()
                break
            key = target_key(tgt)
            rec = ensure_entry(data, key, today_str(now_fn()))
            save_state(data, cfg=cfg, path=state_file)
            logger.info(ROUND_CHECK_LOG, rounds, str(tgt))
            try:
                page, prof_state = _open_target(cfg, logger, hk, tgt)
            except Exception as exc:  # noqa: BLE001 - 单目标失败绝不能拖垮整个模式
                if _is_abort(exc):
                    raise
                _commit_switch(hk, False)      # ★ v1.0.7：切换收尾（只关旧标签，不关窗）
                logger.warning(TARGET_FAIL_LOG, tgt, f"主页打不开：{exc}")
                total_failed += 1
                continue
            if page is None:
                _commit_switch(hk, False)      # ★ v1.0.7：切换收尾（只关旧标签，不关窗）
                logger.warning(TARGET_FAIL_LOG, tgt, "主页打不开（没拿到页面）")
                total_failed += 1
                continue
            try:
                works = _scan_target(cfg, logger, hk, page)
            except Exception as exc:  # noqa: BLE001
                if _is_abort(exc):
                    raise
                # ★ v1.0.7：扫不到作品也算"这次切换收尾"（旧目标的标签收掉，窗口保留）
                _commit_switch(hk, False)
                logger.warning(TARGET_FAIL_LOG, tgt, f"扫不到作品：{exc}")
                total_failed += 1
                continue
            # ★ v1.0.7：**新目标的页面已经就绪（能定位到主页/作品列表）** →
            #   现在才关旧目标的标签（窗口保留，不关窗不开窗）
            _commit_switch(hk, bool(works))
            # ★ v1.0.11：扫完作品列表再判一次存活（这一轮可能已经把页面跑死了）
            if not _check_alive():
                reason = _giveup()
                break
            if not works:
                logger.warning(TARGET_FAIL_LOG, tgt, "主页一条作品都扫不到")
                total_failed += 1
                touch_check(data, key, cfg=cfg, path=state_file, now=now_fn(), result="扫不到作品")
                continue

            rec = ensure_entry(data, key, today_str(now_fn()))
            threshold = new_works_max_age_hours(cfg)
            # ★ v1.0.19（本次）③：「一次检测 N 个作品」= `actions.new_works_check_count`
            #   （控制台那个「一次检测 [N] 个」输入框；默认 1，夹 1~10）。
            #   老配置没写过这一项 → `new_works_check_count()` 自动回退老那套
            #   （每个目标 N 条作品 / new_works_scan_count），老行为不丢。
            scan_limit = new_works_check_count(cfg)
            user_n = _user_video_count(cfg)
            if user_n <= 0:
                logger.info(SCAN_COUNT_FALLBACK_LOG,
                            getattr(getattr(cfg, "actions", cfg), "max_videos", None), scan_limit)
            split = WorkSplit()
            worked_skipped = 0        # ★ v1.0.19：已做过、**占配额但没做动作**的条数
            verdicts: list = []       # ★ v1.0.19：本轮每个作品的判定结论（拼进 CHECK_COUNT_LOG）
            if threshold <= 0:
                # ★ v1.0.9：阈值 0/负 → 回退旧的"是否今天"日历判定（老行为不丢，日志里说明）
                logger.info(THRESHOLD_FALLBACK_LOG, _fmt_minutes(getattr(
                    getattr(cfg, "actions", cfg), "new_works_max_age_hours", 0)))
                split = classify_works(works, rec.get("processed") or [], rec.get("old") or ())
                for w in split.already:
                    logger.info(DEDUPE_LOG, w.index, w.aweme_id)
                for w in split.not_today:
                    logger.info(OLD_WORK_LOG, w.index, w.aweme_id, w.time_text or "（上一轮已确认不是今天）")
                todo = list(split.today) + list(split.unknown)
                # ★ v1.0.10：同样只保留前 scan_limit 条（"按顺序看前 N 条"）
                if scan_limit > 0 and len(todo) > scan_limit:
                    todo = todo[:scan_limit]
                logger.info(TODAY_COUNT_LOG, len(split.today))
            else:
                # ★ v1.0.19（本次）③⑤：**每轮都从最新作品开始检测，一共检测 N 个**
                #   · 列表是"新的在上" → 取**最前面 N 张**（第 1 张 = 最新）；
                #   · 今天**已经做过**的也**算这 N 个的配额**（用户字面意思："一次检测几个"）——
                #     它们只在循环里记「已做过跳过」，**绝不做任何动作**；
                #   · N 用 `new_works_check_count(cfg)`（控制台「一次检测 N 个」，默认 1，夹 1~10）；
                #     老配置没写过这一项 → 回退老那套（每个目标 N 条作品 / new_works_scan_count）。
                done_ids = {str(x) for x in (rec.get("processed") or ())}
                check_n = new_works_check_count(cfg)
                todo = list(works[:check_n]) if check_n > 0 else list(works)
                if todo:
                    logger.info(ROUND_FROM_NEWEST_LOG, rounds, todo[0].aweme_id)
                logger.info(SCAN_COUNT_LOG,
                            SCAN_SRC_USER if user_n > 0 else SCAN_SRC_FALLBACK,
                            check_n, worked_skipped, len(works))
                logger.info(
                    "%s：阈值 %s 小时 → 本轮检测 %d 条（**从最新那张开始**；已做过的也占配额）",
                    TIME_SRC_AUTHOR_ROW, _fmt_minutes(threshold), len(todo),
                )
            if split.unknown:
                logger.info(
                    "%s（其中 %d 条卡片上没时间文案 → 按「推荐的进入方式」点开作品读发布时间）",
                    NO_TIME_TEXT_LOG, len(split.unknown),
                )

            done_here = 0
            did_actions = 0
            looked = 0          # ★ v1.0.9：本轮"点开看过"几条（受 scan_limit 限制）
            for i, w in enumerate(todo, 1):
                # ② 手动停止 / 到点 → **秒停**：立刻结束整个模式（不再点下一张卡片、不去浏览）
                #   ★ v1.0.14：作品之间现在多了"回推荐页浏览 + 切下一个作品"两段，
                #   所以这里**每一轮循环都要重新判一次**（否则会多做一条）。
                if reason:
                    break
                if _stop_requested(stop_token):
                    reason = END_REASON_STOP
                    break
                elapsed_min = (float(now_fn()) - t0) / 60.0
                if minutes > 0 and elapsed_min >= minutes:
                    reason = END_REASON_TIME % _fmt_minutes(minutes)
                    break
                # ★ v1.0.11：每个作品开工前判一次存活（判定优先于求值）
                if not _check_alive():
                    reason = _giveup()
                    break
                # ★ v1.0.9：一轮最多"点开看" scan_limit 条 → 到量就停本轮扫描
                #   （列表是"新的在上"，这条限制只为容忍**置顶**旧作品）
                # ★ v1.0.10：scan_limit = 用户设置的「作品条数」（max_videos）；
                #   "今天已工作过"的那些在 build todo 时就跳过了，**不占这个额度**。
                #   注意：这里**不 break**，只是把剩下的条目跳过 ——
                #   这样"到达上限"那一行日志一定会在本轮收尾时打出来（旧版 break 掉就没了）。
                if threshold > 0 and looked >= scan_limit:
                    continue
                # ★ v1.0.19（本次）③⑤：**今天已经做过的作品也占这 N 个的配额**，
                #   但**绝不做任何动作**（不点卡片、不点赞/收藏/评论）→ 记一行跳过，看下一条。
                if threshold > 0 and str(w.aweme_id) in done_ids:
                    looked += 1
                    worked_skipped += 1
                    verdicts.append(CHECKED_WORKED_LOG % i)
                    logger.info(CHECKED_WORKED_LOG, i)
                    logger.info(WORKED_SKIP_LOG, w.aweme_id)
                    logger.info(DEDUPE_LOG, w.index, w.aweme_id)
                    consec_fail = 0
                    continue
                try:
                    outcome, wout = _process_one_work(
                        cfg, logger, hk, page, prof_state, w, i, len(todo),
                        state=data, key=key, state_file=state_file, now_fn=now_fn, dry_run=dry_run,
                        threshold=threshold,
                    )
                except Exception as exc:  # noqa: BLE001 - 单个作品失败 → 继续下一个作品
                    if _is_abort(exc):
                        # 停止运行是"秒停"：等着的那些 sleep 会抛出来 → 这里转成正常收尾
                        reason = END_REASON_STOP
                        break
                    total_failed += 1
                    consec_fail += 1
                    verdicts.append(CHECKED_FAIL_LOG % i)
                    logger.warning(
                        "【新作品 %d/%d】%s 处理时出错（继续下一个作品）：%s", i, len(todo), w.aweme_id, exc
                    )
                    if hk.sleep is not None and consec_fail >= 3:
                        logger.warning(CONSEC_FAIL_LOG, consec_fail, 60)
                        # ★ v1.0.19⑥：这里的 60 秒等待**绝不能吞掉"停止运行"**
                        #   （吞掉就意味着"点了停止还要等满 60 秒"）
                        try:
                            hk.sleep(60.0)
                        except Exception as exc:  # noqa: BLE001
                            if _is_abort(exc):
                                reason = END_REASON_STOP
                                break
                        consec_fail = 0
                    continue
                looked += 1
                if outcome == "processed":
                    done_here += 1
                    total_processed += 1
                    did_actions += 1
                    consec_fail = 0
                    verdicts.append(CHECKED_FRESH_LOG % i)
                elif outcome in ("old", "skipped"):
                    # ★ v1.0.9：太旧 → **只跳过这一条**，继续看下一条（最多 scan_count 条）
                    consec_fail = 0
                    verdicts.append(CHECKED_OLD_LOG % i)
                    if threshold <= 0:
                        # 旧的"是否今天"日历判定：主页是"新的在上"，一条不是今天 → 后面更旧
                        if not w.pinned:
                            logger.info(OLD_STOP_LOG, w.index)
                            break
                elif outcome == "unknown":
                    # ★ v1.0.9：读不到 / 解析不出时间 → **不做**（宁可不做也不猜），
                    #   但绝不再"什么都不做直接退出"：继续看下一条（受 scan_count 限制）。
                    consec_fail = 0
                    verdicts.append(CHECKED_UNREAD_LOG % i)
                elif outcome == "failed":
                    total_failed += 1
                    consec_fail += 1
                    verdicts.append(CHECKED_FAIL_LOG % i)
                if consec_fail >= 3 and hk.sleep is not None:
                    logger.warning(CONSEC_FAIL_LOG, consec_fail, 60)
                    # ★ v1.0.19⑥：同上 —— "停止运行"要**立刻**退出（RunAborted 不吞）
                    try:
                        hk.sleep(60.0)
                    except Exception as exc:  # noqa: BLE001
                        if _is_abort(exc):
                            reason = END_REASON_STOP
                            break
                    consec_fail = 0
                # ★★★ v1.0.19（本次）③：**只有"真做了四连"的那条**才走后面这段
                #   （关作者主页标签 → 回推荐页浏览 → 重新打开作者主页）；
                #   太旧 / 已做过 / 读不出时间 → **只回作者主页点下一张卡片**继续判断，
                #   不走"关标签 + 浏览"（那会把一轮检测拖得非常久，用户要的是"一次检测 N 个"）。
                if outcome != "processed":
                    continue
                # ★★★ v1.0.14（缺陷①②④）：**每个作品处理完（= 四连做完）之后**：
                #   ① 先回推荐页浏览（每 30 秒滑一个、不互动、可中断）；
                #   ② 目标作品之间 → 用**播放器右侧下箭头**切到下一个作品（每 30 秒一个）+ 校验 id 变了；
                #   ③ 再进入下一个作品（点卡片 / 就地按箭头切）。
                # ★★★ v1.0.18（用户点名的新顺序）：**先关作者主页标签 → 回推荐页浏览 → 重新打开作者主页**：
                #   ① `close_profile_tab_after_work`（关作者主页标签 + 该作品产生的临时标签；窗口保留）；
                #   ② `browse_between_works`（**在一个推荐页标签里**浏览设定时长，每 30 秒滑一个）；
                #   ③ `reopen_profile_for_next_work`（新标签页重新打开作者主页，推荐进入方式）→
                #      下一轮循环从这一页点下一张作品卡片；④ 循环。
                #   给了 `hk.close_profile_tab` 才走新顺序；没给（老单测/干跑）= v1.0.17 的老顺序，不回归。
                if reason or _stop_requested(stop_token):
                    continue
                _was_stopped = _stop_requested(stop_token)
                v18_cycle = getattr(hk, "close_profile_tab", None) is not None
                more_to_do = False
                if v18_cycle:
                    # ★ v1.0.18 ①：**先关作者主页标签**（关前/关后标签数写进日志）
                    close_profile_tab_after_work(
                        cfg, logger, hk, stop_token, work_index=i, total=len(todo),
                    )
                    # 后面还有没有"还没做过"的作品？（决定浏览完要不要重新打开作者主页）
                    for _rest in todo[i:]:
                        if str(_rest.aweme_id) not in {str(x) for x in (rec.get("processed") or ())}:
                            more_to_do = True
                            break
                try:
                    browse_between_works(
                        cfg, logger, hk, stop_token, work_index=i, total=len(todo),
                        # ★ v1.0.14：到最后一个作品时，这一段的收尾话术换成"进入下一轮检测"
                        next_hint=(WORK_BROWSE_NEXT_LOG if i < len(todo) else WORK_BROWSE_LOOP_LOG),
                    )
                except Exception as exc:  # noqa: BLE001
                    if _is_abort(exc):
                        reason = END_REASON_STOP
                        break
                    logger.debug("%s：%s", PAGE_GONE_DEBUG_SKIP, exc)
                if not _was_stopped and _stop_requested(stop_token):
                    # 假钩子/干跑在浏览里"模拟停止" → 清掉标记，后面的流程照走
                    #   （真机 StopToken 只读，清不掉；真停止会以 RunAborted 抛出去）
                    _unset_stop(stop_token)
                if v18_cycle:
                    # ★ v1.0.18 ③：浏览结束 → **重新打开作者主页**（新标签页）→ 下一轮从新页点卡片
                    if more_to_do and not _stop_requested(stop_token) and not reason:
                        new_page, new_state = reopen_profile_for_next_work(
                            cfg, logger, hk, stop_token, nth=i + 1, total=len(todo),
                        )
                        if new_page is not None:
                            page = new_page
                            prof_state = new_state or prof_state
                        else:
                            # 打不开 → 本轮不再往下做（下一条/下一轮再试），**绝不猜**
                            logger.info(WORK_BROWSE_TARGET_LOG, tgt)
                            break
                    if hk.enforce_minimized is not None:
                        try:
                            hk.enforce_minimized("重新打开作者主页后")
                        except Exception:  # noqa: BLE001
                            pass
                # ★ v1.0.14（缺陷④）：**目标作品之间** → 用播放器右侧下箭头切到下一个作品
                #   （每 30 秒一个；切完必须校验作品 id 变了 → 没变重试一次并记录）。
                #   · "作品之间"= 从第 i 个切到第 i+1 个 → **最后一个作品不再切**（本轮收尾走回推荐页）；
                #   · "切换前 id" 取**现场值**（`hk.current_work_id`），这样校验的是真实变化。
                #   · ★ v1.0.18：走新顺序时**不再用箭头就地切**（已换成"关作者主页 → 推荐页 → 重开作者主页"）。
                if i < len(todo) and not v18_cycle:
                    try:
                        switch_to_next_work(
                            cfg, logger, hk, stop_token, nth=i, before_id=w.aweme_id,
                            enforce=hk.enforce_minimized,
                        )
                    except Exception as exc:  # noqa: BLE001
                        if _is_abort(exc):
                            reason = END_REASON_STOP
                            break
                        logger.warning("目标作品之间切下一个作品出错（继续流程）：%s", exc)
                    if hk.enforce_minimized is not None:
                        try:
                            hk.enforce_minimized("目标作品之间浏览后")
                        except Exception:  # noqa: BLE001
                            pass
                if _stop_requested(stop_token):
                    reason = END_REASON_STOP
                    break

            # ★ v1.0.18：这个目标做完了 → **把它的作者主页标签收掉**（同一窗口换标签，不关窗）；
            #   下一轮/下一个目标重新走"推荐进入方式"开一个新标签页。
            #   · 只在"确实还留着一个活着的作者主页标签"时才关 —— 否则会打出一行
            #     `关闭前 2 个 → 关闭后 2 个`（没有可关的）的误导日志。
            if getattr(hk, "close_profile_tab", None) is not None and _profile_tab_alive(prof_state):
                close_profile_tab_after_work(
                    cfg, logger, hk, stop_token, work_index=len(todo), total=len(todo),
                )

            rec = ensure_entry(data, key, today_str(now_fn()))
            # ★ v1.0.19（本次）③：用户点名的形态 ——
            #   `本轮检测条数=N（第 1 个：太旧跳过；第 2 个：符合 → 做）`
            try:
                logger.info(CHECK_COUNT_LOG, len(todo), "；".join(verdicts) or "（一条都没判定）")
            except Exception:  # noqa: BLE001
                pass
            if threshold > 0 and scan_limit > 0 and looked >= scan_limit:
                # ★ v1.0.19（本次）③：检测满 N 个 → 回推荐页浏览（用户点名的形态）
                try:
                    logger.info(CHECK_LIMIT_BACK_LOG, looked)
                except Exception:  # noqa: BLE001
                    pass
            if threshold > 0 and scan_limit > 0 and len(todo) >= scan_limit:
                # ★ v1.0.10：本轮检测条数**到了用户设置的上限** → 这一行一定要打出来
                #   （旧版是在循环里 break，日志会丢；现在统一在这里收尾）
                logger.info(SCAN_LIMIT_LOG, looked, scan_limit)
            logger.info(TARGET_ROUND_LOG, tgt, len(todo), done_here)
            touch_check(
                data, key, cfg=cfg, path=state_file, now=now_fn(),
                result=(f"本轮检测 {len(todo)} 条（已工作过 {worked_skipped} 条跳过）；"
                        f"处理 {done_here} 个（看过 {looked} 条；"
                        f"已处理累计 {len(rec.get('processed') or [])}）"),
            )
            if did_actions == 0 and not todo:
                logger.info(NO_NEW_LOG)
            elif did_actions == 0 and threshold > 0:
                # ★ v1.0.9：有候选但一条都没做（都太旧 / 时间读不出来）→ 也是"没有够新的作品"
                logger.info(NO_NEW_LOG)
            if reason:
                break
            # ⑥ ★ v1.0.14（缺陷②）：一轮结束 → **先回推荐页（校验不是「精选」）** →
            #   按设置时长浏览（每 30 秒滑一个）→ 再进入下一轮检测。
            #   用户原话：「第一轮巡查做完后停在「精选」大厅不动了，应该是返回推荐页浏览再继续监测」。
            try:
                loop_back_to_recommend(cfg, logger, hk, stop_token, round_no=rounds)
            except Exception as exc:  # noqa: BLE001
                if _is_abort(exc):
                    raise
                # ★ v1.0.11：页面在浏览时被关掉 → 交给下一轮开头的存活判定去重开
                #   （**绝不**把这个异常当成"被停止"）
                logger.debug("%s：%s", PAGE_GONE_DEBUG_SKIP, exc)
            if _stop_requested(stop_token):
                reason = END_REASON_STOP
                break
        logger.info(ROUND_END_LOG, rounds, (float(now_fn()) - t0) / 60.0, total_processed)
        if reason:
            break

    elapsed = (float(now_fn()) - t0) / 60.0
    logger.info(END_LOG, elapsed, total_processed)
    if reason:
        logger.info("结束原因：%s", reason)
    # ★ v1.0.19（本次）⑥：**停止后统一收尾** ——
    #   ① 关掉作者主页标签（同一窗口换标签，绝不关窗）；
    #   ② 复核回后台（最小化，不置前）；
    #   ③ 写用户点名的那一行 `已停止（用时 X 分 Y 秒）`。
    #   全程 try/except：收尾失败绝不影响"已经停下来"这个事实，也绝不抛异常。
    if reason == END_REASON_STOP:
        try:
            if getattr(hk, "close_profile_tab", None) is not None:
                close_profile_tab_after_work(
                    cfg, logger, hk, stop_token, work_index=0, total=0,
                )
        except Exception as exc:  # noqa: BLE001
            logger.debug("停止收尾：关作者主页标签失败（忽略）：%s", exc)
        try:
            if hk.enforce_minimized is not None:
                hk.enforce_minimized("停止运行后的收尾（回到后台）")
        except Exception as exc:  # noqa: BLE001
            logger.debug("停止收尾：复核最小化失败（忽略）：%s", exc)
        try:
            total_sec = max(0, int(round(elapsed * 60.0)))
            logger.info(STOP_DONE_LOG, total_sec // 60, total_sec % 60)
        except Exception:  # noqa: BLE001
            pass
    # ★ v1.0.11：模式结束 → 解除"长循环保护"（之后窗口按正常收尾关闭）
    if hk.unprotect is not None:
        try:
            hk.unprotect()
        except Exception as exc:  # noqa: BLE001
            logger.debug("解除长循环保护失败（忽略）：%s", exc)
    return {
        "rounds": rounds,
        "processed": total_processed,
        "failed": total_failed,
        "reason": reason,
        "minutes": elapsed,
        # ★ v1.0.11：恢复连续失败 3 次 → **干净结束**，`stopped` 依旧是 False
        #   （沿用现有语义：这不算"被停止"，也不许把整批任务算成"被停止"）
        "stopped": _stop_requested(stop_token),
        "recover_failed": bool(getattr(guard, "exhausted", False)),
        "recover_attempts": int(getattr(guard, "attempts_made", 0) or 0),
    }


def _commit_switch(hk: "LoopHooks", ready: bool) -> None:
    """★ v1.0.7：新页面就绪 → 通知"可以关旧目标的标签了"（**绝不关窗**，只换标签）。

    任何异常都吞掉：切换收尾失败绝不能影响"今天的新作品"这件事本身。
    """
    cb = getattr(hk, "commit_switch", None)
    if cb is None:
        return
    try:
        cb(bool(ready))
    except Exception:  # noqa: BLE001
        pass


def _is_abort(exc: BaseException) -> bool:
    """是不是"点了停止运行 / Ctrl+C"那类异常（要原样抛出去，不能被容错吞掉）。"""
    if isinstance(exc, KeyboardInterrupt):
        return True
    try:
        from .control import RunAborted

        return isinstance(exc, RunAborted)
    except Exception:  # noqa: BLE001
        return False


def _new_works_minutes(cfg) -> float:
    """配置里的运行分钟数（0 / 空 / 写坏 = 不限时）。"""
    try:
        fn = getattr(getattr(cfg, "actions", cfg), "new_works_minutes_value", None)
        if callable(fn):
            return float(fn() or 0)
        return max(0.0, float(getattr(getattr(cfg, "actions", cfg), "new_works_minutes", 0) or 0))
    except Exception:  # noqa: BLE001
        return 0.0


def _open_target(cfg, logger, hk: LoopHooks, tgt: str):
    """① 用推荐方式进该目标主页（返回 (page, prof_state)；失败 → (None, None)）。"""
    if hk.open_profile is None:
        return None, None
    res = hk.open_profile(tgt)
    if res is None:
        return None, None
    if isinstance(res, tuple):
        page = res[0] if len(res) > 0 else None
        st = res[1] if len(res) > 1 else None
        return page, (st if isinstance(st, dict) else {})
    return res, {}


def _scan_target(cfg, logger, hk: LoopHooks, page):
    """② 扫作品列表 → WorkItem 列表（没钩子 → 空列表）。"""
    if hk.scan_works is None:
        return []
    return works_from_scan(hk.scan_works(page) or [])


def _process_one_work(
    cfg, logger, hk: LoopHooks, page, prof_state, w: WorkItem, i: int, total: int,
    *, state: dict, key: str, state_file, now_fn, dry_run: bool = False,
    threshold: float | None = None,
) -> tuple[str, dict]:
    """处理一个候选作品，返回 `(结果, 证据)`；结果是
    "processed" / "old" / "skipped" / "unknown" / "failed"（★ v1.0.9 新增 skipped）。

    判定（★ v1.0.9 用户点名改的口径）：
      ① `threshold > 0` → 用**作品页左下角作者行的时间**（`@昵称 · 14小时前`）算**年龄小时数**：
         `年龄 <= 阈值` 且 id 没做过 → 做推荐+点赞+收藏+评论；否则 → `skipped`（跳过这条，看下一条）；
         解析不出来 → `unknown`（不做，但**继续看下一条**，绝不"什么都不做就退出"）。
      ② `threshold <= 0` → 回退旧的"是否今天"日历判定（`old` / `unknown`，老行为不变）。

    重要：**只用"推荐的进入方式"** —— 从作者主页点它自己的那张卡片（绝不 goto 作品链接）。
    证据 dict：`{"time_text","raw_row","age","threshold","verdict","source"}`（进日志 + 单测断言）。
    """
    ev: dict = {"time_text": "", "raw_row": "", "age": None, "threshold": threshold,
                "verdict": "", "source": TIME_SRC_AUTHOR_ROW}
    if threshold is None:
        threshold = new_works_max_age_hours(cfg)
    ev["threshold"] = threshold
    # ③ 回到作者主页列表（复用同一个标签页）→ 点第 w.index 张卡片
    prof_page = page
    if hk.ensure_profile is not None:
        got = hk.ensure_profile(prof_state, w.index)
        if got is not None:
            prof_page = got
    clicked = False
    if hk.click_card is not None:
        clicked = bool(hk.click_card(prof_page, w))
    if not clicked:
        logger.warning("【新作品 %d/%d】%s 没点到作品卡片 → 跳过这条（不退回 goto 作品链接）",
                       i, total, w.aweme_id)
        return "failed", ev
    # ★ v1.0.18（用户点名的日志）：`【作品 i/N】从作者主页点开作品卡片：<id>`
    #   —— 证明每个作品都是"从作者主页点卡片"进来的（推荐进入方式），不是 goto 作品链接。
    log_card_click(logger, w, i, total)

    # ④ 读"作品页左下角作者行的时间"（v1.0.9 的第一手来源；真实属性优先，文案兜底）
    time_text = clean_time_text(w.time_text)
    raw_row = ""
    if hk.read_time_text is not None:
        try:
            got_text = clean_time_text(hk.read_time_text(prof_page, w))
        except Exception as exc:  # noqa: BLE001
            if _is_abort(exc):
                raise
            logger.debug("读左下角时间出错（当读不出来处理）：%s", exc)
            got_text = ""
        if got_text:
            time_text = got_text
    raw_row = time_text
    if hk.read_author_row is not None:
        try:
            raw_row = str(hk.read_author_row(prof_page, w) or "").strip() or raw_row
        except Exception as exc:  # noqa: BLE001
            if _is_abort(exc):
                raise
            logger.debug("读作者行原文出错（当读不出来处理）：%s", exc)
    merged = author_time_text(raw_row, time_text)
    ev["raw_row"] = raw_row
    ev["time_text"] = merged

    if threshold > 0:
        # ---------- ★ v1.0.9：小时阈值判定 ----------
        age = text_age_hours(merged)
        ev["age"] = age
        if age is None:
            # 解析失败 → 一律"不做"，并把**原始文案 + dump 提示**记进日志（方便以后校准）
            logger.info(UNPARSED_LOG, w.aweme_id, raw_row or merged or "（空）")
            logger.info("（校准用）[%s] 左下角作者行原文=%s｜解析后文案=%s｜dump 文件名见 debug/（同一时刻的 *.html）",
                        w.aweme_id, raw_row or "（空）", merged or "（空）")
            touch_check(state, key, cfg=cfg, path=state_file, now=now_fn(),
                        result=f"时间解析不出：{raw_row or '（空）'}")
            ev["verdict"] = "unparsed"
            return "unknown", ev
        if is_fresh_enough(age, threshold):
            ev["verdict"] = "fresh"
            logger.info(NEW_BY_AGE_LOG, w.aweme_id, merged, age, threshold)
        else:
            ev["verdict"] = "old"
            logger.info(SKIP_OLD_LOG, w.aweme_id, merged, age, threshold)
            mark_old(state, key, w.aweme_id, cfg=cfg, path=state_file, now=now_fn(), time_text=merged)
            return "skipped", ev
    else:
        # ---------- 回退：旧的"是否今天"日历判定 ----------
        verdict = is_today_text(merged)
        if verdict is None:
            logger.info(UNKNOWN_WORK_LOG, w.index, w.aweme_id)
            touch_check(state, key, cfg=cfg, path=state_file, now=now_fn(), result="时间文案读不出来")
            ev["verdict"] = "unparsed"
            return "unknown", ev
        if verdict is False:
            logger.info(OLD_WORK_LOG, w.index, w.aweme_id, merged or "（空）")
            mark_old(state, key, w.aweme_id, cfg=cfg, path=state_file, now=now_fn(), time_text=merged)
            ev["verdict"] = "old"
            return "old", ev
        ev["verdict"] = "today"
        logger.info(NEW_WORK_LOG, i, total, w.aweme_id, merged or "（空）")

    logger.info(HIT_WORK_LOG, w.index, w.aweme_id, merged or "（空）",
                TIME_SRC_AUTHOR_ROW if not w.time_text else "主页卡片")
    if dry_run:
        logger.info("（试运行）只检测：这条够新，不做推荐/点赞/收藏/评论")
        return "unknown", ev

    # ⑤ ★ v1.0.14：**四连 = 推荐（按 P 一次）→ 点赞 → 收藏 → 评论**（用户口径）
    res: dict = {}
    if hk.do_work is not None:
        logger.info("四连顺序：推荐（按 P 一次）→ 点赞 → 收藏 → 评论")
        res = hk.do_work(prof_page, w, merged) or {}
    logger.info(
        NEW_WORK_DONE_LOG, i, total, w.aweme_id,
        _result_word(res.get("recommend")), _result_word(res.get("like")),
        _result_word(res.get("collect")), _result_word(res.get("comment")),
    )
    if str(res.get("skipped") or "") == "recommended":
        # ★ v1.0.20（本次②）：用户点名的"跳过"口径 —— 四连一个都没做
        try:
            logger.info("【新作品 %d/%d】%s：左下角「已推荐」→ 本作品**四连全部跳过**"
                        "（推荐/点赞/收藏/评论都没做，避免取消已生效的推荐）",
                        i, total, w.aweme_id)
        except Exception:  # noqa: BLE001
            pass
    # ⑥ 立刻落盘（每个作品处理完就写一次，中途停止也不丢"已处理"）
    #   ★ v1.0.14：这一次写盘同时记下「已处理」+「四连各步的成败」（合并后的养号监测口径）
    mark_action_done(
        state, key, w.aweme_id, res, cfg=cfg, path=state_file, now=now_fn,
        result=f"已处理：推荐={_result_word(res.get('recommend'))} 点赞={_result_word(res.get('like'))} "
               f"收藏={_result_word(res.get('collect'))} 评论={_result_word(res.get('comment'))}",
    )
    return "processed", ev


def _browse_between(cfg, logger, hk: LoopHooks, stop_token) -> None:
    """⑥ 回大厅 → 进推荐页浏览（每 30 秒滑一个、不互动、可中断）；**检测间隔就是它**。

    没给钩子（单测/干跑）→ 只记一行日志，不做事。
    """
    if _stop_requested(stop_token):
        return
    secs = _browse_seconds(cfg)
    logger.info(BROWSE_LOG, f"{secs:.0f}", _recommend_scroll_seconds(cfg))
    if hk.browse is None:
        return
    try:
        hk.browse()
    except Exception as exc:  # noqa: BLE001 - 浏览失败只记日志，不影响下一轮检测
        if _is_abort(exc):
            raise
        # ★ v1.0.11：页面/浏览器已经关掉 → **当成"这一轮浏览就此结束"**，
        #   不把它记成"浏览出错"（更不刷屏），交给主循环的存活判定去重开浏览器。
        from .alive import is_page_gone

        if is_page_gone(exc):
            logger.debug("%s：%s", PAGE_GONE_DEBUG_SKIP, exc)
            return
        logger.warning("推荐页浏览出错（继续下一轮检测）：%s", exc)


def _gap_plan(cfg) -> tuple[str, float, float]:
    """间隔计划（★ 与 runner._gap_plan 同一套配置：actions.gap_*）。"""
    acts = getattr(cfg, "actions", cfg)
    fn = getattr(acts, "gap_range", None)
    if callable(fn):
        try:
            unit, lo, hi = fn()
            return str(unit), float(lo), float(hi)
        except Exception:  # noqa: BLE001
            pass
    return "second", 8.0, 20.0


def _browse_seconds(cfg) -> float:
    """★ v1.0.14："回推荐页浏览"的时长（秒）。

    优先 `actions.new_works_browse_*`（默认 `minute` 2~5 分钟 —— 用户要的是"按设置时间浏览"）；
    没写就回退老那套 `actions.gap_*`（**老配置行为不丢**）。
    """
    import random as _random

    acts = getattr(cfg, "actions", cfg)
    fn = getattr(acts, "recommend_browse_seconds", None)
    if callable(fn):
        try:
            lo, hi = fn()
            lo, hi = float(lo), float(hi)
            if hi < lo:
                lo, hi = hi, lo
            return max(1.0, float(_random.uniform(lo, hi)))
        except Exception:  # noqa: BLE001
            pass
    unit, lo, hi = _gap_plan(cfg)
    if hi < lo:
        lo, hi = hi, lo
    secs = _random.uniform(lo, hi) * (60.0 if unit == "minute" else 1.0)
    return max(1.0, float(secs))


def _recommend_scroll_seconds(cfg) -> float:
    """推荐页每多少秒滑一个（★ v1.0.14：合并后走 `new_works_scroll_every`，默认 30 秒）。"""
    acts = getattr(cfg, "actions", cfg)
    fn = getattr(acts, "new_works_scroll_every", None)
    if callable(fn):
        try:
            return max(1.0, float(fn()))
        except Exception:  # noqa: BLE001
            pass
    fn = getattr(acts, "recommend_scroll_every", None)
    if callable(fn):
        try:
            return max(1.0, float(fn()))
        except Exception:  # noqa: BLE001
            pass
    try:
        return float(getattr(acts, "recommend_scroll_seconds", 30.0) or 30.0)
    except (TypeError, ValueError):
        return 30.0


# ============================================================
#  五、真机实现（浏览器动作：全部复用 v1.0.5 那套，绝不另写第二套）
# ============================================================
def real_hooks(
    cfg, logger, session, humanizer, *, entry_page, store=None, pool=None, me: str = "",
    rec_on: bool = False, dry_run: bool = False, on_login=None, on_alert=None,
    callbacks: dict | None = None, session_box: dict | None = None,
) -> LoopHooks:
    """把"浏览器动作"接上真实实现（作者主页标签页 / 点卡片 / 读发布时间 / 三连+推荐 / 推荐页浏览）。

    ★ v1.0.11：多两个口子（都在返回值里）：
      · `alive`  —— 存活判定（**优先于**任何求值）；
      · `reopen` —— 发现页面/浏览器已死 → 重新走一遍打开流程（窗口池 + 登录态检查 +
                    把入口页摆回抖音首页），成功后把新会话交给外层（`session_box`）。
    """
    from . import alive as alive_mod
    from . import feed
    from . import runner as runner_mod
    from . import selectors as S
    from . import session_reuse
    from . import tabswitch
    from .video import VideoPage

    box = session_box if session_box is not None else {"session": session}
    if box.get("session") is None:
        box["session"] = session

    ctx: dict = {
        "profile_page": None,        # 作者主页那个标签页（**跨目标复用同一个**，不越开越多）
        "entry_page": entry_page,    # 搜索页/大厅页（不关掉；推荐页浏览就在这一页做）
        "recommend_page": None,      # ★ v1.0.18：**推荐页标签**（浏览只在这一页做，绝不被误关）
        "prof_state": {},            # 交给 runner._ensure_profile_tab 的状态盒子
        "video": None,
        "rec_on": bool(rec_on),
        "me": me,
        "store": store,
        "pool": list(pool or []),
        "temps": [],                 # 本轮临时记的"今天新作品"（每个目标清零）
        "last_target": "",           # ★ v1.0.11：恢复正常后"刚才在盯谁"
        "reopens": 0,                # ★ v1.0.11：这次运行重开了几次浏览器
        "dead_reason": "",           # ★ v1.0.12：最近一次判定为"死"的原因
    }

    def _get_session_page():
        try:
            p = session.page
        except Exception:  # noqa: BLE001
            return None
        try:
            return p if (p is not None and not p.is_closed()) else None
        except Exception:  # noqa: BLE001
            return None

    def _keep_pages(*drop) -> list:
        """★ v1.0.18：**必须保住的标签**（推荐页 / 入口页 / 当前作者主页 / 当前工作页）。

        `drop` 里的页面会被排除（例如"刚刚关掉的作者主页标签"）。
        去重 + 丢掉 None/已关闭的 —— 交给 `tabswitch.enforce_tab_limit(keep=…)`。
        """
        out: list = []
        for p in (ctx.get("recommend_page"), ctx.get("entry_page"), ctx.get("profile_page"),
                  _get_session_page()):
            if p is None or any(p is d for d in drop):
                continue
            if any(p is o for o in out):
                continue
            out.append(p)
        return out
    #: ★ v1.0.12：存活判定器（看门狗与主循环共用同一个实例）
    from .liveness import Liveness as _Liveness

    live = _Liveness(logger, mode_label=NEW_WORKS_MODE_LABEL, interval=10.0,
                     unresponsive_after=10.0, probe_wait=20.0)
    live.set_session(session)
    #: 看门狗读它判断"连接还在但探测失败多久"（跨线程只读字典，安全）
    liveness_box: dict = {"fail_seconds": 0.0, "dead": False}

    def _enforce(reason: str, suppress: bool = False) -> bool:
        """★ v1.0.12：**窗口状态复核** —— 每次可能影响窗口状态的操作之后都调一次。

        用户报的现象：首次最小化之后，**进作者主页 / 新开标签 / 切目标 / 恢复重开**
        又会把窗口弹到前台。这里保证"复核完还是最小化"，并且每类操作只记一条日志：
        `窗口状态复核=minimized（新开标签后）`。
        ★ v1.0.14：实现抽到模块级 `_enforce_mode_minimized`（**单一入口**，三条路共用）。
        ★ v1.0.19（本次）④：`suppress=True` = **新开标签 / 进主页这一段**专用 ——
          这段里 Chrome 会把窗口抬成 normal，**绝不能**被误判成"用户点了窗口"
          （否则就会进 manual_override → 挪到屏幕内 + 置前 = 你看到的"检测时每次都弹窗"）。
        """
        return _enforce_mode_minimized(session, cfg, logger, reason=reason, suppress=suppress)

    def _wire(video_obj):
        """把控制层的验证码回调挂到 VideoPage 上（工作页可能换）。"""
        try:
            cb = callbacks or {}
            video_obj.on_captcha = cb.get("on_captcha")
            video_obj.on_comment_posted = cb.get("on_comment_posted")
            video_obj.on_captcha_passed = cb.get("on_captcha_passed")
            video_obj.on_captcha_wait = cb.get("on_captcha_wait")
            video_obj.on_captcha_timeout = cb.get("on_captcha_timeout")
            video_obj.on_captcha_kind = cb.get("on_captcha_kind")
        except Exception:  # noqa: BLE001
            pass
        try:
            if cb and cb.get("on_page") is not None:
                cb["on_page"](video_obj.page)
        except Exception:  # noqa: BLE001
            pass
        return video_obj

    def _open_profile(tgt: str, use_known_url: bool = False, nth: int = 0):
        """① 推荐进入方式：搜索该抖音号 → 作者主页。

        ★ v1.0.7（用户要求 A）：**切换目标 = 同一个窗口里换标签** ——
          · 新目标的作者主页在**新标签页**里打开（不再"把旧目标那个主页标签 goto 掉"）；
          · 旧目标的作者主页标签**先登记**、等新主页确认就绪（扫到作品）之后才关
            （见 `run_new_works_loop` 里的 `_commit_switch`）；
          · 窗口 / context 全程复用（`session_reuse` 窗口池），**绝不关窗开窗**。

        ★ v1.0.18：`use_known_url=True`（= 上一个作品做完、**重新打开同一个作者的主页**）
          → **作者主页 URL 已知就直接用**（省掉一次搜索），打开方式仍是**新标签页 + 推荐进入方式**；
          没试成 → 记一行日志，退回常规流程（搜索 → 主页），**绝不因此跳过这个目标**。
          `nth` 是调用方要报的"第几次进入"（0 = 自己按次数算）。
        """
        n = int(nth or 0) or (int(ctx["prof_state"].get("entries") or 0) + 1)
        prof = ctx.get("profile_page")
        ctx["last_target"] = str(tgt or "")      # ★ v1.0.11：恢复后日志里说明"还在盯谁"
        try:
            old_prof = prof if runner_mod._page_alive(prof) else None
        except Exception:  # noqa: BLE001
            old_prof = None
        # ★ v1.0.18：重新打开同一个作者主页时，URL 已知就直接用
        known_url = str(ctx.get("prof_state", {}).get("profile_url") or "") if use_known_url else ""
        # 登记这次切换（第一个目标不算"切换"，不会多开标签）
        ctx["switch_state"] = tabswitch.begin_switch(
            session, logger, tgt, create_tab=False,
            pending=[old_prof] if old_prof is not None else [],
        )
        st = ctx["switch_state"]

        def _opener(u: str):
            """★ v1.0.31：**在"当前工作标签"里导航**打开这个目标的作者主页（不新开标签）。

            老实现是 `session.new_page()` + goto（新标签页）；本轮按用户硬要求
            「除验证码/点任务栏/Ctrl+Alt+D/扫码登录，窗口绝不出现」改成单标签导航。
            """
            page = None
            if getattr(session, "single_tab", False):
                # 单标签：直接在当前工作标签里导航（下面统一调 navigate）
                try:
                    page = session.page if session.page is not None else (old_prof or None)
                except Exception:  # noqa: BLE001
                    page = old_prof
            else:
                try:
                    # 不带 URL：下一行统一 goto（少一次导航；也避免"新页还没就绪就判死"）
                    page = session.new_page() if hasattr(session, "new_page") else None
                except Exception as exc:  # noqa: BLE001
                    logger.debug("新标签页打开作者主页失败（改用当前页）：%s", exc)
                    page = None
            if page is None:
                # 降级：退回"复用旧的那个主页标签"（窗口照样复用，不关窗不开窗）
                page = old_prof
            if page is None:
                try:
                    page = session.page
                except Exception:  # noqa: BLE001
                    page = None
            if page is None:
                return None
            try:
                from douyin_auto import focus as _focus_mod

                _focus_mod.navigate_same_tab(page, u, logger, reason="进作者主页",
                                             session=session)
            except Exception as exc:  # noqa: BLE001
                logger.debug("打开作者主页失败：%s", exc)
                return None
            try:
                humanizer.sleep(2.0, 3.2)
            except Exception:  # noqa: BLE001
                pass
            try:
                session.page = page
            except Exception:  # noqa: BLE001
                pass
            # ★ v1.0.7：不再 page.bring_to_front()（平时不抢焦点；只有验证码才抬窗口）
            st["new_page"] = page
            # ★ v1.0.31：单标签导航 = 旧目标被这次导航直接替换，没有"旧标签"要关
            st["same_tab"] = True
            st["pending"] = []
            # ★ v1.0.12：导航之后**复核窗口状态**（Chrome 可能把窗口抬起来）
            # ★ v1.0.19④：suppress=True —— 这段的 normal **不是**你点的，
            #   只复核回最小化，绝不进 manual_override、绝不置前（零弹窗）
            _enforce("进作者主页后（同一标签导航）", suppress=True)
            # ★ v1.0.18：进入次数**先加再报**，而且与调用方给的 `nth` 对齐
            #   （"推荐页浏览结束 → 重新打开作者主页（第 2 次进入）"和这一行必须是同一个数）
            ctx["prof_state"]["entries"] = int(n)
            logger.info("作者主页已就绪（第 %d 次进入；同一标签导航，不新开标签、不关窗）", int(n))
            return page

        known_try = False
        if known_url:
            # ★ v1.0.18：**已知作者主页链接** → 直接在新标签页里打开（推荐进入方式 + 新标签页）
            try:
                got_url, _nm = _open_profile_u(known_url, _opener)
            except Exception as exc:  # noqa: BLE001
                if _is_abort(exc):
                    raise
                logger.warning(REOPEN_PROFILE_FALLBACK_LOG, f"已知链接打开出错：{exc}")
                got_url = ""
            known_try = bool(got_url)
            if not known_try:
                logger.warning(REOPEN_PROFILE_FALLBACK_LOG, known_url[:110])
        try:
            author_url, author_name = (
                (known_url, "") if known_try
                else _open_profile_u(
                    tgt,
                    _opener if getattr(cfg.target, "source", "") == "search" else None,
                )
            )
        except Exception as exc:  # noqa: BLE001
            if _is_abort(exc):
                raise
            logger.warning(TARGET_FAIL_LOG, tgt, f"搜索/打开主页失败：{exc}")
            return None, None
        if not author_url:
            logger.warning(TARGET_FAIL_LOG, tgt, "搜索没搜到该目标（综合/用户都试过）")
            return None, None
        page = None
        try:
            cur = session.page
            if cur is not None and not cur.is_closed():
                page = cur
        except Exception:  # noqa: BLE001
            page = None
        if page is None:
            page = prof
        if page is None:
            return None, None
        ctx["profile_page"] = page
        st = ctx["prof_state"]
        st["profile_page"] = page
        st["profile_url"] = author_url
        st["total"] = 0
        st.setdefault("entries", 0)
        st.setdefault("reopened", 0)
        # ★ v1.0.12：进目标主页之后**复核窗口状态**（每类操作记一条）
        # ★ v1.0.19④：suppress=True —— 见 `_enforce()` 的说明（进主页这一段绝不弹窗）
        _enforce(ENFORCE_AFTER_OPEN_REASON, suppress=True)
        logger.info("目标「%s」主页已就绪：%s", tgt, str(author_url)[:110])
        return page, st

    def _open_profile_u(q: str, opener=None):
        """★ v1.0.18：**按一次给定的进入方式**打开主页（单一出口，返回 `(主页链接, 昵称)`）。

        `_open_profile`（首次进入：搜索抖音号）和 `_reopen_profile`（做完一个作品之后
        **按已知作者主页链接重新打开**）都走这里 —— 进入方式一个字都不变（**推荐进入方式**）。
        """
        return feed.open_target_profile(entry_page, cfg, logger, humanizer, q, opener)

    def _scan_works(page):
        """② 扫作品列表（带重试）；同时记下"作者名"给后面的动作日志用。"""
        return feed.scan_profile_works_all(page, cfg, logger, humanizer)

    def _ensure_profile(prof_state, nth: int):
        """③ 回到作者主页列表（复用/重新打开），返回可点卡片的 page。

        ★ v1.0.19（本次）④：回作者主页 / 重新打开这一页之后**再复核一次最小化**
          （`suppress=True`：这里出现的 normal 是 Chrome 自己抬的，**不是**用户点的），
          保证"监测时打开目标主页不弹窗"。
        """
        page = runner_mod._ensure_profile_tab(
            session, prof_state or ctx["prof_state"], logger, humanizer, nth,
            fallback_page=entry_page,
        )
        _enforce("回作者主页列表后（复核最小化）", suppress=True)
        return page

    def _click_card(page, w: WorkItem) -> bool:
        """从作者主页点第 w.index 张作品卡片（**推荐进入方式**；点不到就跳过，不 goto）。"""
        from .feed import VideoTarget

        tgt = VideoTarget(
            aweme_id=w.aweme_id, url=w.url, author="", author_url=str(ctx["prof_state"].get("profile_url") or ""),
            title=w.title, source="profile", in_place=False,
        )
        ok = runner_mod._click_work_card(page, tgt, logger, humanizer, nth=w.index)
        if ok:
            try:
                runner_mod._log_recommend_layout(session.page or page, logger)
            except Exception:  # noqa: BLE001
                pass
        return ok

    def _cur_page():
        """当前工作页（点完卡片后可能是 session.page）。"""
        try:
            cur = session.page
            if cur is not None and not cur.is_closed():
                return cur
        except Exception:  # noqa: BLE001
            pass
        return ctx.get("profile_page")

    def _read_time_text(page, w: WorkItem) -> str:
        """④ ★ v1.0.9：读**作品页左下角作者行的时间**（`@昵称 · 14小时前`）。

        三级取证（真实属性优先，文案兜底）：
          ① **当前工作页**（从作者主页点卡片进来的推荐版式）→ 跑 `S.WORK_AUTHOR_TIME_JS`：
             先在页面里找"整段就是时间文案"的元素，挑**最靠左下角**那个（= 作者行那段时间）；
             找不到再找作者昵称那一行、切 **`·` 后面那段**；
          ② 还读不到 → 老做法兜底：`S.WORK_PUBLISH_TIME_JS`（`发布时间：2026-07-11 20:07:16`）；
          ③ 还读不到 → 用**专用只读标签页**打开这条作品读一遍（**只读时间、不做任何互动**；
             真正做推荐/点赞/收藏/评论仍在①那个「从作者主页点卡片进来的推荐版式」页面上，
             进入方式一个字没变）。这个标签页是**复用一个**的，不会越开越多。
        """
        cur = _cur_page() or page
        text = _author_time_from_page(cur, w, "当前页")
        if not text:
            text = _time_from_page(cur, w, "当前页")
        if text:
            return text
        # ② 只读取证页（复用同一个标签页）
        #    ★ v1.0.31：**单标签模式下跳过这一步** —— 取证页原本靠"再开一个标签"，
        #    现在若拿当前标签去导航，会把"从作者主页点卡片进来的推荐版式"页面顶掉
        #    （后面的推荐/点赞/收藏/评论全在那个版式上做）→ 宁可读不到时间，
        #    也绝不新开标签 / 绝不把工作页顶掉（用户口径："绝不显示"优先）。
        probe = ctx.get("probe_page")
        if getattr(session, "single_tab", False):
            if probe is None:
                logger.debug("单标签模式：跳过只读取证页（不新开标签；时间读不到就当读不出）")
            return ""
        if probe is None or not runner_mod._page_alive(probe):
            try:
                probe = session.new_page("") if hasattr(session, "new_page") else None
            except Exception as exc:  # noqa: BLE001
                logger.debug("开只读取证页失败（当作读不出时间）：%s", exc)
                probe = None
            ctx["probe_page"] = probe
            # ★ v1.0.19④：开只读取证页也是我们自己开的标签 → 复核回最小化（绝不像用户点击那样弹窗）
            _enforce("只读取证页打开后（复核最小化）", suppress=True)
        if probe is None:
            return ""
        try:
            probe.goto(w.url or f"https://www.douyin.com/{w.kind}/{w.aweme_id}",
                       wait_until="domcontentloaded")
            try:
                humanizer.sleep(1.6, 2.6)
            except Exception:  # noqa: BLE001
                pass
        except Exception as exc:  # noqa: BLE001
            logger.debug("只读取证页打开作品失败（当作读不出时间）：%s", exc)
            return ""
        try:
            text = _author_time_from_page(probe, w, "只读取证页")
            if not text:
                text = _time_from_page(probe, w, "只读取证页")
        finally:
            # 把工作页切回"点卡片进来的那一个"，后面的推荐/点赞/收藏/评论仍在推荐版式上做
            try:
                session.page = cur
            except Exception:  # noqa: BLE001
                pass
            # ★ v1.0.7：不再 cur.bring_to_front()（平时不抢焦点；只有验证码才抬窗口）
        return text

    def _read_author_row(page, w: WorkItem) -> str:
        """★ v1.0.9：读左下角作者信息行的**整段原文**（`@昵称 · 14小时前`）→ 日志留证据用。"""
        cur = _cur_page() or page
        try:
            info = S.eval_js(cur, S.WORK_AUTHOR_TIME_JS, logger=logger) or {}
        except Exception as exc:  # noqa: BLE001
            logger.debug("读作者行原文失败（当作读不出来）：%s", exc)
            return ""
        raw = str(info.get("rawRow") or "").strip()
        if raw:
            logger.info("作品 [%s] 左下角作者行原文=「%s」（来源=%s）",
                        w.aweme_id, raw, str(info.get("source") or "?"))
        return raw

    def _author_time_from_page(pg, w: WorkItem, where: str) -> str:
        """★ v1.0.9：在某一页上读**左下角作者行的时间**（读不出来返回空串）。"""
        try:
            info = S.eval_js(pg, S.WORK_AUTHOR_TIME_JS, logger=logger) or {}
        except Exception as exc:  # noqa: BLE001
            logger.debug("读左下角作者行时间 JS 失败（%s，当作读不出来）：%s", where, exc)
            return ""
        text = str(info.get("timeText") or "").strip()
        src = str(info.get("source") or "")
        raw = str(info.get("rawRow") or "").strip()
        if text or raw:
            logger.info("作品 [%s] 左下角作者行=%s（时间文案=%s，来源=%s/%s）",
                        w.aweme_id, raw or "（空）", text or "（空）", where, src or "?")
        return text

    def _time_from_page(pg, w: WorkItem, where: str) -> str:
        """在某一页上读发布时间文案（读不出来返回空串）。"""
        try:
            info = S.eval_js(pg, S.WORK_PUBLISH_TIME_JS, logger=logger) or {}
        except Exception as exc:  # noqa: BLE001
            logger.debug("读发布时间 JS 失败（%s，当作读不出来）：%s", where, exc)
            return ""
        text = str(info.get("timeText") or "").strip()
        src = str(info.get("source") or "")
        if text:
            logger.info("作品 [%s] 的时间文案=%s（来源=%s/%s）", w.aweme_id, text, where, src or "?")
        return text

    def _do_work(page, w: WorkItem, time_text: str) -> dict:
        """⑤ 推荐（按 P 一次）→ 点赞 → 收藏 → 评论（全部沿用 v1.0.5 的实现）。"""
        cur = _cur_page() or page
        video = ctx.get("video")
        if video is None or getattr(video, "page", None) is not cur:
            old = video
            video = VideoPage(cur, session.context, cfg, logger, humanizer)
            try:
                video.inherit_captcha_callbacks(old)
            except Exception:  # noqa: BLE001
                pass
            video = _wire(video)
            ctx["video"] = video
        try:
            video.set_card_entry(True)
        except Exception:  # noqa: BLE001
            pass
        try:
            if me:
                video.my_name = me
        except Exception:  # noqa: BLE001
            pass
        out: dict = {"recommend": None, "like": None, "collect": None, "comment": None}
        stop = getattr(humanizer, "stop_token", None)

        # ★ v1.0.20（本次②）：**先判"这条作品左下角是不是已经显示「已推荐」"**。
        #   用户口径（逐字）：
        #     「遇到推荐过的作品不会跳过，还是继续操作导致**推荐被取消**。」
        #     「作品**左下角作者的昵称会有"已推荐"的记录**」+「是**昵称的上面那一行**」。
        #   为什么必须在**按 P 之前**判：P 是开关 —— 已推荐过的作品再按一下 = 取消推荐。
        #   判定为已推荐 → **整个作品跳过**（不按 P、不点赞、不收藏、不评论），
        #   日志固定 `作品 <id> 左下角显示「已推荐」→ 跳过（避免取消已生效的推荐）`；
        #   探测失败/读不到 → **不跳过**（按未推荐处理，只记日志）。
        skip_rec = False
        try:
            skip_rec = should_skip_recommended(video, w.aweme_id, logger)
        except Exception as exc:  # noqa: BLE001
            if _is_abort(exc):
                raise
            logger.debug("「已推荐」探测出错（按未推荐处理，照常做四连）：%s", exc)
            skip_rec = False
        if skip_rec:
            out["skipped"] = "recommended"
            return out

        # 5.1 推荐：进作品后第一时间关连播 → 等 recommend_press_wait 秒 → **按一次 P**
        if ctx.get("rec_on"):
            try:
                pre = runner_mod.recommend_before_actions(cfg, video, logger, humanizer, stop)
                out["recommend"] = pre
            except Exception as exc:  # noqa: BLE001
                if _is_abort(exc):
                    raise
                logger.warning(runner_mod.RECOMMEND_DEGRADE_TEXT, f"推荐步骤出错（继续点赞/收藏/评论）：{exc}")
        else:
            logger.info("推荐：跳过（没勾选「推荐（评论后按 P）」）")

        # 5.2 点赞 / 5.3 收藏 / 5.4 评论（先读状态、只点一次，逻辑全在 VideoPage 里）
        acts = getattr(cfg, "actions", cfg)
        store = ctx.get("store")
        first = True
        for kind, label in (("like", "点赞"), ("collect", "收藏"), ("comment", "评论")):
            if not bool(getattr(acts, kind, False)):
                continue
            if not first:
                try:
                    runner_mod._pre_action_wait(cfg, kind, cur, logger, humanizer, stop)
                except Exception:  # noqa: BLE001
                    pass
            else:
                first = False
                try:
                    runner_mod._pre_action_wait(cfg, kind, cur, logger, humanizer, stop)
                except Exception:  # noqa: BLE001
                    pass
            try:
                if kind == "like":
                    res = video.do_like()
                elif kind == "collect":
                    res = video.do_collect()
                else:
                    text = ""
                    try:
                        text, how = runner_mod._pick_comment_text(cfg, logger, ctx["pool"], store, w)
                        logger.info("评论来源=「%s」→ %s", how, text or "（没挑到，跳过）")
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("挑评论出错：%s", exc)
                    if not text and ctx["pool"]:
                        import random as _random

                        text = _random.choice(ctx["pool"])
                    res = video.do_comment(text)
            except Exception as exc:  # noqa: BLE001
                if _is_abort(exc):
                    raise
                logger.warning("%s 出错（继续下一个动作/作品）：%s", label, exc)
                continue
            out[kind] = res
            if store is not None:
                try:
                    store.mark_action(w.aweme_id, kind, bool(getattr(res, "ok", False)),
                                      str(getattr(res, "detail", "") or ""))
                    store.save()
                except Exception as exc:  # noqa: BLE001
                    logger.debug("记账失败（忽略）：%s", exc)
            logger.info("%s：%s", label, getattr(res, "line", lambda: str(res))())
        # 5.5 账本（数据面板）：推荐/点赞/收藏/评论各记一笔
        if store is not None:
            try:
                from . import stats as _stats

                acct = str(getattr(cfg.browser, "artifact_tag", "") or "")
                for kind in ("like", "collect", "comment"):
                    r = out.get(kind)
                    if r is not None and bool(getattr(r, "ok", False)):
                        _stats.log_action(cfg, acct, me or "", kind, w.aweme_id,
                                          w.author or "", str(w.title or ""))
            except Exception as exc:  # noqa: BLE001
                logger.debug("写账本失败（忽略）：%s", exc)
        return out

    def _ensure_recommend_tab():
        """★ v1.0.18：**准备一个推荐页标签**（`?recommend=1`），返回 page（失败 → None）。

        用户口径：
          「关掉作者的这个页面之后，**再进入推荐**（推荐页浏览），**再进作者的页面**，然后循环」。
        所以浏览必须在**一个明确的推荐页标签**里做，不再"顺手用窗口的第一个标签"：
          · 已经有一个推荐页标签 → **复用它**（`RECOMMEND_TAB_REUSE_LOG`）；
          · 入口页本身就是**首页/推荐页**（不是搜索结果页）→ 就用它当推荐页标签（goto 到
            `?recommend=1` 并复核，不再多开标签）；
          · 否则（入口页是搜索结果页 / 没有可用标签）→ **新开一个标签**打开推荐页。
        落地 url 被 302 到 `/jingxuan`（精选）→ 走 v1.0.14 的 `back_to_recommend_real` 纠正并复核。
        """
        home = "https://www.douyin.com/?recommend=1"
        page = ctx.get("recommend_page")
        if not runner_mod._page_alive(page):
            page = None
        if page is None:
            cand = ctx.get("entry_page")
            try:
                curl = str(cand.url or "") if cand is not None else ""
            except Exception:  # noqa: BLE001
                curl = ""
            # 入口页可用（首页 / 已经在推荐页 / 本来就是 ?recommend=1）→ 拿它当推荐页标签
            if runner_mod._page_alive(cand) and _recommend_page_url_ok(curl):
                page = cand
                try:
                    if HOME_RECOMMEND_URL_MARK not in curl:
                        page.goto(home, wait_until="domcontentloaded")
                        try:
                            humanizer.sleep(1.2, 2.2)
                        except Exception:  # noqa: BLE001
                            pass
                except Exception as exc:  # noqa: BLE001
                    logger.debug("入口页切到推荐页出错（继续用这一页）：%s", exc)
            else:
                try:
                    page = session.new_page() if hasattr(session, "new_page") else None
                except Exception as exc:  # noqa: BLE001
                    logger.debug("新开推荐页标签失败（退回当前页）：%s", exc)
                    page = None
                if page is None:
                    page = _cur_page() or cand
                if page is None:
                    return None
                try:
                    page.goto(home, wait_until="domcontentloaded")
                    try:
                        humanizer.sleep(1.2, 2.2)
                    except Exception:  # noqa: BLE001
                        pass
                except Exception as exc:  # noqa: BLE001
                    logger.debug("打开推荐页失败（继续在本页浏览）：%s", exc
                                 )
        ctx["recommend_page"] = page
        # ★ v1.0.14 思路：落到「精选」就纠正回推荐页并**复核**（不是精选才算数）
        try:
            url = str(page.url or "")
        except Exception:  # noqa: BLE001
            url = ""
        if _url_is_jingxuan(url) or not _recommend_page_url_ok(url):
            logger.info(RECOMMEND_TAB_FIX_LOG, url[:110])
            try:
                url2 = str(back_to_recommend_real(page, cfg, logger, humanizer,
                                                   stop_token=getattr(humanizer, "stop_token", None)) or "")
            except Exception as exc:  # noqa: BLE001
                logger.debug("纠正回推荐页出错（继续按本页浏览）：%s", exc)
                url2 = ""
            if url2 and not _url_is_jingxuan(url2):
                logger.info(RECOMMEND_TAB_FIXED_LOG, url2[:110])
                url = url2
        try:
            session.page = page
        except Exception:  # noqa: BLE001
            pass
        logger.info(RECOMMEND_TAB_OPEN_LOG, (url or "（没拿到 url，按推荐页继续）")[:110])
        # ★ v1.0.12 沿用：可能影响窗口状态的操作之后复核一次（用户：除验证码全程不弹窗）
        # ★ v1.0.19④：suppress=True —— 准备推荐页标签也是我们自己开标签，绝不弹窗
        _enforce("准备推荐页标签后", suppress=True)
        # ★ 标签数上限（沿用 tabswitch.enforce_tab_limit）：推荐页 / 入口页 / 作者主页必须保住
        try:
            tabswitch.enforce_tab_limit(session, _keep_pages(), logger)
        except Exception as exc:  # noqa: BLE001
            logger.debug("标签数限制失败（忽略）：%s", exc)
        return page

    def _browse(secs: float | None = None) -> int:
        """⑥ 回大厅 → 进推荐页浏览（复用 runner 那**一套**：open_lobby_recommend + _wait_recommend）。

        ★ v1.0.14：返回**实际滑动次数**；`secs` 由调用方传（= 主循环算好的那次浏览时长），
        不再自己重算 —— 这样"日志里的分钟数"和"真正浏览的时长"一定是同一个值。

        ★ v1.0.18（用户点名）：**在【推荐页标签】里浏览** —— 作者主页标签此刻已经关掉
        （`_close_profile_tab`），这里先 `_ensure_recommend_tab()` 把推荐页标签摆好
        （`?recommend=1`，落到「精选」就纠正并复核），再在这一页按设定时长浏览（每 30 秒滑一个）。
        """
        page = _ensure_recommend_tab()
        if page is None:
            page = ctx.get("entry_page")
        if not runner_mod._page_alive(page):
            page = _cur_page()
        if page is None:
            return 0
        use = float(secs) if secs is not None else _browse_seconds(cfg)
        runner_mod.open_lobby_recommend(page, cfg, logger, humanizer)
        n = runner_mod._wait_recommend(page, cfg, logger, humanizer, use,
                                       getattr(humanizer, "stop_token", None))
        ctx["recommend_page"] = page
        try:
            # ★ v1.0.18：浏览完**停在推荐页标签**上（作者主页等浏览结束后重新打开）
            session.page = page
        except Exception:  # noqa: BLE001
            pass
        # ★ v1.0.14：回推荐页浏览之后复核窗口状态（用户：除验证码全程不弹窗）
        # ★ v1.0.19④：suppress=True —— 浏览这段的 normal 不是用户点的，只复核回最小化
        _enforce("作品之间回推荐页浏览后", suppress=True)
        try:
            return max(0, int(n or 0))
        except (TypeError, ValueError):
            return 0

    # ==========================================================
    #  ★ v1.0.18：推荐模式的标签页生命周期（用户点名）
    #   做完一个作品 → ① 关作者主页标签 ② 回推荐页浏览 ③ 重新打开作者主页 → 循环
    # ==========================================================
    def _close_profile_tab() -> dict:
        """★ v1.0.18 ①：**关掉【作者主页】标签页 + 这个作品产生的临时标签**（窗口保留）。

        用户原话：「我要的是应该**先关闭作者的这个页面**，然后**再进入推荐**…」

        口径（逐条）：
          · 关的对象 = `ctx["profile_page"]`（作者主页/作品页那个标签）；
          · **绝不误关**：验证码所在标签（`tabswitch.close_pages` 自己会跳过并记日志）、
            推荐页标签（`ctx["recommend_page"]`）、登录窗口（它不在这个 context 的
            `pages` 里，天然碰不到）、**当前工作页**（`session.page`，例如当前页还是它时就不关）；
          · 关之前先把 `session.page` 挪到"推荐页/入口页"，避免"关掉的页还是当前页"；
          · 关不掉（异常）→ 只记一行日志，**继续流程**；
          · 返回 `{"before","after","closed"}`（用户要求日志里写"关闭前 N 个 → 关闭后 M 个"）。
        """
        ev = {"before": 0, "after": 0, "closed": 0}
        try:
            ev["before"] = int(tabswitch.count_tabs(session))
        except Exception:  # noqa: BLE001
            ev["before"] = 0
        prof = ctx.get("profile_page")
        # ① 先把"当前页"从作者主页上挪走（不然 close_pages 会保护它、关不掉）
        try:
            cur = session.page
        except Exception:  # noqa: BLE001
            cur = None
        if prof is not None and cur is prof:
            nxt = None
            for cand in (ctx.get("recommend_page"), ctx.get("entry_page")):
                if cand is not None and cand is not prof and runner_mod._page_alive(cand):
                    nxt = cand
                    break
            if nxt is None:
                # 没有别的可用标签 → **不关**（关了就成"没有页面可用"了）
                logger.info(CLOSE_PROFILE_KEEP_LOG)
                ev["after"] = ev["before"]
                return ev
            try:
                session.page = nxt
            except Exception:  # noqa: BLE001
                pass
        # ② 只关"作者主页标签"（验证码标签 / 推荐页 / 入口页由 close_pages + keep 保护）
        pend = []
        if prof is not None and runner_mod._page_alive(prof):
            pend.append(prof)
        try:
            ev["closed"] = int(tabswitch.close_pages(
                session, pend, logger, reason="作者主页标签（作品已做完，v1.0.18）") or 0)
        except Exception as exc:  # noqa: BLE001
            logger.debug(CLOSE_PROFILE_FAIL_LOG, exc)
            ev["closed"] = 0
        # ③ 本子上把作者主页清掉（下一条作品要**重新打开**一个全新标签，不复用旧的）
        ctx["profile_page"] = None
        st = ctx.get("prof_state")
        if isinstance(st, dict):
            st["profile_page"] = None
        try:
            ev["after"] = int(tabswitch.count_tabs(session))
        except Exception:  # noqa: BLE001
            ev["after"] = 0
        # ④ 标签数上限（沿用 tabswitch.enforce_tab_limit）：必要的标签全部保住
        try:
            tabswitch.enforce_tab_limit(session, _keep_pages(), logger)
        except Exception as exc:  # noqa: BLE001
            logger.debug("标签数限制失败（忽略）：%s", exc)
        try:
            ev["after"] = int(tabswitch.count_tabs(session))
        except Exception:  # noqa: BLE001
            pass
        return ev

    def _reopen_profile(nth: int = 1, total: int = 1):
        """★ v1.0.18 ③：**推荐页浏览结束 → 重新打开作者主页**（新标签页、推荐进入方式）。

        用户原话：「…然后**再进作者的页面**，然后**循环**」。
        · 新标签页打开（`_open_profile` 内部就是 `session.new_page()` + goto）；
        · 进入方式一直是**推荐进入方式**（搜索 / 已知主页链接）；
        · 日志 `推荐页浏览结束 → 重新打开作者主页（第 i+1 次进入）`（由
          `reopen_profile_for_next_work` 统一打，保证顺序可断言）；
        · 打不开 → 返回 `(None, None)`（调用方本轮不再往下做）。
        """
        tgt = str(ctx.get("last_target") or "")
        try:
            page, st = _open_profile(tgt, use_known_url=True, nth=int(nth))
        except Exception as exc:  # noqa: BLE001
            if _is_abort(exc):
                raise
            logger.warning(REOPEN_PROFILE_DEAD_LOG + "：%s", exc)
            return None, None
        if page is None:
            return None, None
        # ★ 标签数上限：作者主页 / 推荐页 / 入口页保住，多余的闲置标签收掉
        try:
            tabswitch.enforce_tab_limit(session, _keep_pages(), logger)
        except Exception as exc:  # noqa: BLE001
            logger.debug("标签数限制失败（忽略）：%s", exc)
        return page, st

    def _advance_next(*, verify: bool = False, nth: int = 1) -> dict:
        """★ v1.0.14（缺陷④）：**目标作品之间**用播放器**右侧的上/下箭头**切到下一个作品。

        真机口径（用户逐字）：
          「用播放器右侧的上下箭头按钮（真机 dump 校准：`data-e2e`/class/aria；
            也可能是 `ArrowUp`/`ArrowDown` 键）每 30 秒切换到下一个作品；
            切换后**必须校验**作品 id 变了」。
        实现顺序：
          ① `S.eval_js(page, ARROW_JS)` 找 `[data-e2e="video-switch-next-arrow"]`（右侧下箭头）
             —— 找到就**真点它**（人一样点，带停顿）；
          ② 找不到 → 记 `ARROW_NOE2E_LOG` 并用**键盘 ArrowDown** 兜底（用户说"也可能是按键"）；
          ③ 轮询等作品 id 变化（最多 ~8 次 × 1.2~2.0 秒）→ **必须校验 id 变了**；
             `verify=True`（重试那一次）时再多等一轮；没变就返回旧 id（调用方记录）。
        返回 `{"before","after","changed","how"}`；**绝不暂停视频**（只点箭头/按键）。
        """
        page = _cur_page() or ctx.get("profile_page")
        before = ""
        try:
            cur_info = feed.current_video(page) or {}
            before = str(cur_info.get("aweme_id") or "")
        except Exception:  # noqa: BLE001
            before = ""
        how = ""
        clicked = False
        sel = ""
        try:
            info = S.eval_js(page, ARROW_JS, logger=logger) or {}
            sel, how = _next_arrow_selector(info)
        except Exception as exc:  # noqa: BLE001
            logger.debug("找右侧下箭头出错（改用 ArrowDown）：%s", exc)
        if sel:
            try:
                loc = page.locator(sel).first
                humanizer.click(page, loc, label="右侧下箭头（下一个作品）")
                clicked = True
            except Exception as exc:  # noqa: BLE001
                logger.debug("点右侧下箭头失败（改用 ArrowDown）：%s", exc)
        if not clicked:
            logger.info(ARROW_NOE2E_LOG)
            how = how or "键盘 ArrowDown"
            try:
                page.keyboard.press("ArrowDown")
                clicked = True
            except Exception as exc:  # noqa: BLE001
                logger.debug("按 ArrowDown 失败：%s", exc)
        if clicked and not how:
            how = "右侧下箭头"
        # 日志如实写明走的是哪条路（点了真按钮 / 退回按键），单测按这个断言
        if sel and clicked:
            logger.info("已点右侧下箭头（%s）→ 等下一条作品出现", sel)
        elif clicked:
            logger.info(ARROW_PRESS_LOG)
        else:
            logger.info(ARROW_PRESS_LOG)
        after = before
        rounds = 9 if verify else 8
        for _ in range(rounds):
            try:
                humanizer.sleep(1.2, 2.0)
            except Exception:  # noqa: BLE001
                pass
            try:
                now_id = str((feed.current_video(page) or {}).get("aweme_id") or "")
            except Exception:  # noqa: BLE001
                now_id = ""
            if now_id and now_id != before:
                after = now_id
                break
            after = now_id or after
        return {"before": before, "after": after, "changed": bool(after and after != before),
                "how": how}

    def _current_work_id() -> str:
        """★ v1.0.14：读**当前作品 id**（切作品前后校验用；读不出来返回空串）。"""
        page = _cur_page() or ctx.get("profile_page")
        try:
            return str((feed.current_video(page) or {}).get("aweme_id") or "")
        except Exception:  # noqa: BLE001
            return ""

    def _sleep(secs: float) -> None:
        sleep_interruptible(secs, stop_token=getattr(humanizer, "stop_token", None))

    def _pause(secs: float, stop_token=None) -> None:
        """★ v1.0.14：推荐页浏览"两滑之间" / 目标作品之间"30 秒一个"的可中断等待。"""
        sleep_interruptible(float(secs), stop_token=stop_token or getattr(humanizer, "stop_token", None))

    def _back_to_recommend() -> str:
        """★ v1.0.14（缺陷②）：回推荐页（`?recommend=1`）并**校验落地不是 `/jingxuan`**。"""
        page = ctx.get("entry_page")
        if not runner_mod._page_alive(page):
            page = ctx.get("profile_page")
        if page is None:
            page = _cur_page()
        if page is None:
            return ""
        url = back_to_recommend_real(page, cfg, logger, humanizer,
                                     stop_token=getattr(humanizer, "stop_token", None))
        try:
            session.page = page          # 推荐页浏览 / 下一轮检测都在这一页上
        except Exception:  # noqa: BLE001
            pass
        _enforce("回到推荐页后", suppress=True)
        return url

    def _commit(ready: bool) -> None:
        """★ v1.0.7：新目标的页面就绪了 → **现在才**关旧目标的标签（窗口保留，绝不关窗）。

        ★ v1.0.18：`keep` 用 `_keep_pages()` —— **推荐页标签**也在保护名单里
        （切目标时绝不能把推荐页标签当"旧标签"关掉）。
        """
        st = ctx.get("switch_state")
        if not st:
            return
        keep = _keep_pages()
        tabswitch.commit_switch(session, st, logger, keep=keep, ready=bool(ready))
        ctx["switch_state"] = None
        # ★ v1.0.12：切换目标（关旧标签）之后**复核窗口状态**（用户：切目标后不许再弹出来）
        # ★ v1.0.19④：suppress=True —— 切目标是我们自己的操作，绝不因此弹窗
        _enforce("切换目标后", suppress=True)

    # ==========================================================
    #  ★ v1.0.12：存活判定（可靠版）+ 重新打开（有界 + 节流/熔断）
    # ----------------------------------------------------------
    #  用户报的"反复打开反复关闭"= v1.0.11 的判定把"标签页被关"当成了"浏览器死了"。
    #  现在交给 `liveness.Liveness`：
    #    · 浏览器断开 / 所有标签页都关了 → 死（重开）；
    #    · 当前工作页被关但窗口里还有别的页面 → **换一个继续**（不重开）；
    #    · 连接还在、只是探测连续无响应 → 算"无响应"，**先等**（不重开整窗）；
    #    · 其余（含"窗口被最小化"）一律算活着。
    # ==========================================================
    def _current_page():
        """当前工作页（★ v1.0.12：**总是重新取**，绝不拿已关闭的旧页去判定）。"""
        cur = None
        try:
            cur = getattr(session, "page", None)
        except Exception:  # noqa: BLE001
            cur = None
        try:
            if cur is not None and not runner_mod._page_alive(cur):
                cur = None
        except Exception:  # noqa: BLE001
            cur = None
        if cur is None:
            for cand in (ctx.get("profile_page"), ctx.get("entry_page")):
                try:
                    if cand is not None and runner_mod._page_alive(cand):
                        cur = cand
                        break
                except Exception:  # noqa: BLE001
                    continue
        if cur is not None:
            try:
                session.page = cur          # ★ 把"当前工作页"引用更新到可靠的这一页
            except Exception:  # noqa: BLE001
                pass
        return cur

    def _alive_now():
        """返回 `(还活着?, 原因, 细节)`；细节里有"是不是无响应/要不要换页"。

        ★ 真机校准（v1.0.11 第 2 次真机）：**关闭的"标签页"不算浏览器挂了** ——
          切目标时会主动关掉旧目标的标签（`tabswitch.commit_switch`），
          入口页 / 作者主页标签随时可能变成"已关闭"，那是**正常现象**。
        """
        st = live.check(_current_page())
        if st.get("rebind") is not None:
            # 换了工作页 → 把它认成当前页（后面的动作都在它上面做）
            try:
                session.page = st["rebind"]
            except Exception:  # noqa: BLE001
                pass
        ok = bool(st.get("alive"))
        if not ok:
            ctx["dead_reason"] = str(st.get("reason") or "原因未知")
        else:
            ctx["dead_reason"] = ""
        try:
            if liveness_box is not None:
                liveness_box["fail_seconds"] = live.fail_seconds
                liveness_box["dead"] = bool(st.get("dead"))
        except Exception:  # noqa: BLE001
            pass
        return ok, str(st.get("reason") or ""), st

    def _reopen() -> bool:
        """★ 发现页面/浏览器已死 → **重新走一遍打开流程**（用户口径：最多 3 次）。

        依次做：① 把死会话从窗口池摘掉 → ② `session_reuse.acquire()` 重新开一个窗口
        （同一个操作号、同一个 profile）→ ③ 登录态检查（`ensure_logged_in`）→
        ④ 把入口页摆回抖音首页并重新登记验证码回调 → ⑤ 把新会话交回外层。

        返回 True = 已经可以继续干活（已处理状态 / 轮次 / 剩余时间**全都不动**）。
        """
        nonlocal session, entry_page
        old = session
        try:
            session_reuse.discard(old, logger, reason="页面/浏览器已关闭 → 重新打开")
        except Exception as exc:  # noqa: BLE001
            logger.debug("摘掉已失效的窗口会话失败（忽略）：%s", exc)
        try:
            if old is not None:
                alive_mod.mark_close_by(old, "recover_reopen")
                old.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            new_sess, _reused = session_reuse.acquire(cfg, logger, stop_token=getattr(humanizer, "stop_token", None))
        except Exception as exc:  # noqa: BLE001
            logger.warning("重新打开浏览器失败：%s", exc)
            return False
        try:
            np = new_sess.page
        except Exception:  # noqa: BLE001
            np = None
        if np is None:
            logger.warning("重新打开浏览器后没拿到页面 → 这次算失败")
            try:
                new_sess.close()
            except Exception:  # noqa: BLE001
                pass
            return False
        from .login import ensure_logged_in

        try:
            if not ensure_logged_in(np, cfg, logger, humanizer,
                                    stop_token=getattr(humanizer, "stop_token", None), allow_wait=False):
                logger.warning("重新打开浏览器后**登录态已失效** → 这次恢复算失败（需要重新扫码登录）")
                try:
                    new_sess.close()
                except Exception:  # noqa: BLE001
                    pass
                return False
        except Exception as exc:  # noqa: BLE001
            logger.warning("重新打开浏览器后检查登录态出错：%s", exc)
            try:
                new_sess.close()
            except Exception:  # noqa: BLE001
                pass
            return False
        # 把入口页摆回抖音首页（目标主页由本轮循环用「推荐的进入方式」重新进）
        try:
            np.goto(cfg.login.url, wait_until="domcontentloaded")
        except Exception as exc:  # noqa: BLE001
            logger.debug("重新打开的入口页导航失败（忽略，照旧继续）：%s", exc)
        try:
            from . import focus as focus_mod

            focus_mod.minimize_window(new_sess, cfg, logger, where="恢复后，平时不抢焦点")
            # ★ v1.0.12：恢复重开之后也要复核一次（并且把"窗口状态复核"的记忆清掉，
            #   这样新窗口上的第一次复核会**再记一条**日志，真机报告里有证据）
            focus_mod.reset_enforce_log()
            # ★ v1.0.19④：恢复重开之后也是我们自己的操作 → 复核回最小化，但**绝不置前**
            #   （这里必须显式传 `new_sess`：`_enforce()` 闭包里用的还是被换掉前的旧会话）
            _enforce_mode_minimized(new_sess, cfg, logger,
                                    reason="恢复重开浏览器后（复核最小化）", suppress=True)
        except Exception as exc:  # noqa: BLE001
            logger.debug("恢复后最小化窗口失败（忽略）：%s", exc)
        session = new_sess
        entry_page = np
        box["session"] = new_sess
        ctx["entry_page"] = np
        ctx["profile_page"] = None
        ctx["prof_state"] = {}
        ctx["switch_state"] = None
        ctx["reopens"] = int(ctx.get("reopens") or 0) + 1
        # ★ v1.0.12：存活判定器切到新会话（连续失败计数清零）
        live.set_session(new_sess)
        try:
            liveness_box["fail_seconds"] = 0.0
            liveness_box["dead"] = False
        except Exception:  # noqa: BLE001
            pass
        try:
            if callbacks and callbacks.get("on_page") is not None:
                callbacks["on_page"](np)
        except Exception as exc:  # noqa: BLE001
            logger.debug("恢复后登记工作页失败（忽略）：%s", exc)
        logger.info("浏览器已重新打开（第 %d 次）→ 继续盯目标「%s」（已处理状态/轮次/剩余时间全部保留）",
                    ctx["reopens"], ctx.get("last_target") or "（本轮目标）")
        return True

    return LoopHooks(
        now=time.time,
        open_profile=_open_profile,
        scan_works=_scan_works,
        ensure_profile=_ensure_profile,
        click_card=_click_card,
        read_time_text=_read_time_text,
        read_author_row=_read_author_row,
        do_work=_do_work,
        browse=_browse,
        sleep=_sleep,
        commit_switch=_commit,
        alive=_alive_now,
        alive_why=lambda: str(ctx.get("dead_reason") or ""),
        reopen=_reopen,
        # ★ v1.0.12：重开成功后从零开始算（存活判定器切新会话）
        liveness_reset=lambda: live.set_session(box.get("session") or session),
        enforce_minimized=_enforce,
        liveness=live,
        liveness_box=liveness_box,
        # ★ v1.0.14：合并「养号监测」+ 三处缺陷修复（推荐页浏览 / 回推荐页 / 右侧箭头切作品）
        advance_to_next_work=_advance_next,
        current_work_id=_current_work_id,
        between_works_pause=_pause,
        back_to_recommend=_back_to_recommend,
        browse_recommend=_browse,
        # ★ v1.0.18（用户点名）：推荐模式的标签页生命周期 ——
        #   做完一个作品 → ① 关作者主页标签 ② 回推荐页浏览 ③ 重新打开作者主页 → 循环
        close_profile_tab=_close_profile_tab,
        reopen_profile=_reopen_profile,
    )


def run_new_works_mode(
    cfg,
    logger,
    targets: list | None = None,
    *,
    dry_run: bool = False,
    stop_token=None,
    on_login=None,
    on_alert=None,
    on_login_expired=None,
    on_captcha=None,
    on_captcha_kind=None,
    on_page=None,
    on_captcha_passed=None,
    on_captcha_wait=None,
    on_captcha_timeout=None,
    on_comment_posted=None,
    login_wait: bool = False,
    state_file: str | Path | None = None,
) -> int:
    """真机入口：「只盯今天的新作品」循环监测（开浏览器 → 登录 → 跑主循环）。

    ★ v1.0.14：「养号监测」（别名）合并进这一条路 —— 控制台 / 智能体说「养号监测」也是跑它。
    退出码与 runner.run 一致：0=正常，1=有失败，2=前置条件不满足，130=被停止。
    """
    from . import comments as comments_mod
    from . import focus
    from . import runner as runner_mod
    from .humanize import Humanizer
    from .login import ensure_logged_in
    from .session_reuse import browser_session as _browser_session
    from .state import StateStore

    import random as _random

    tgt_list = _normalize_targets(targets, cfg)

    # ---------- 前置检查：评论素材库 ----------
    pool: list[str] = []
    try:
        raw = comments_mod.load_comments(cfg.comments_file, cfg.comments.format)
        pool = comments_mod.filter_by_length(raw, cfg.comments.min_length, cfg.comments.max_length)
        logger.info("评论素材库：%s（可用 %d 条）", cfg.comments_file.name, len(pool))
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取评论素材库失败（评论将只记失败）：%s", exc)

    if not tgt_list:
        logger.error("新作品模式：没有给目标账号（请在「目标账号库」里选中要盯的目标）")
        return 2

    store = StateStore(cfg.state_file, logger)
    humanizer = Humanizer(cfg.delays, logger, _random.Random(), stop_token=stop_token)
    code = 0
    # ★ v1.0.14：合并后的口径逐条写进日志（用户要求"检测条数跟随每个目标 N 条作品"，
    #   并保留"养号监测 = 别名"这个说法）
    logger.info(MERGE_ALIAS_LOG, MERGED_MODE_NAME)
    _user_n = _user_video_count(cfg)
    logger.info(SCAN_FROM_MAX_VIDEOS_LOG, _user_n if _user_n > 0 else new_works_scan_count(cfg))
    # ★ v1.0.11：会话放进"盒子"里 —— 恢复（重新打开浏览器）时会被换成新会话，
    #   外层收尾也要用**最新的**那个（不能再用旧的死会话）。
    box: dict = {"session": None}
    protect_token: dict = {"token": ""}
    # ★ v1.0.11：卡死看门狗（真机第 3 次实测：杀掉 Chrome 进程后，
    #   `context.new_page()` 这种**没有超时**的调用会把工作线程卡住，
    #   于是存活判定根本没机会跑 → 看门狗负责把浏览器进程结束掉，让那次调用报错返回）
    from . import alive as _alive_mod

    watchdog = _alive_mod.LoopWatchdog(logger, interval=5.0,
                                       session_getter=lambda: box.get("session"))
    # ★ v1.0.12：重开节流/熔断（用户数字：1 次/60 秒、3 次/10 分钟、累计 >5 次就干净结束）
    from .liveness import RestartGovernor as _RestartGovernor

    governor = _RestartGovernor(
        logger, mode_label=NEW_WORKS_MODE_LABEL, noun=RECOVER_NOUN,
        min_interval=60.0, window=600.0, max_per_window=3,
        backoff_base=30.0, backoff_max=300.0, halt_after=5, retry_wait=30.0,
    )
    logger.info(
        "重开节流/熔断已启用：最多 1 次/%.0f 秒、%d 次/%.0f 分钟；"
        "超过就退避 %.0f→%.0f 秒；累计超过 %d 次 → 干净结束该模式（绝不反复开关浏览器）",
        governor.min_interval, governor.max_per_window, governor.window / 60.0,
        governor.backoff_base, governor.backoff_max, governor.halt_after,
    )
    try:
        # ★ v1.0.7：走窗口池 —— 同一个操作号的窗口全程复用（切换目标只换标签，不关窗不开窗）
        with _browser_session(cfg, logger, stop_token=stop_token) as (_sess, _reused):
            session = _sess
            box["session"] = session
            page = session.page
            if not ensure_logged_in(page, cfg, logger, humanizer, stop_token=stop_token, allow_wait=login_wait):
                if on_login_expired is not None:
                    try:
                        on_login_expired()
                    except Exception:  # noqa: BLE001
                        pass
                if on_alert is not None:
                    try:
                        on_alert("⚠ 有账号的登录态已过期，需要重新扫码登录（控制台点「＋ 登录新账号」）")
                    except Exception:  # noqa: BLE001
                        pass
                return 2
            # ★ v1.0.7（用户要求 B）：登录确认之后把窗口最小化（平时不抢焦点；
            #   只有遇到验证码才会恢复出来提醒你）
            try:
                focus.minimize_window(session, cfg, logger, where="新作品模式，平时不抢焦点")
            except Exception as exc:  # noqa: BLE001
                logger.debug("最小化窗口失败（忽略）：%s", exc)
            # 先把"本次操作的是哪个账号"报出来
            from .video import VideoPage

            video = VideoPage(page, session.context, cfg, logger, humanizer)
            me = ""
            try:
                me = video.my_nickname() or ""
            except Exception:  # noqa: BLE001
                me = ""
            logger.info("=" * 62)
            logger.info("本次操作的抖音账号：%s", me or "（没能确认，建议先跑 python main.py --whoami 核对）")
            logger.info("=" * 62)
            if on_login is not None:
                try:
                    on_login(me, getattr(video, "_my_sec_uid", ""), video.my_avatar())
                except Exception as exc:  # noqa: BLE001
                    logger.debug("回调记录账号信息失败：%s", exc)
            if on_page is not None:
                try:
                    on_page(page)
                except Exception:  # noqa: BLE001
                    pass

            rec_on = bool(runner_mod.recommend_on(cfg))
            logger.info("推荐功能：%s", "已勾选（按 P 一次，之后不再做任何推荐动作）" if rec_on else "未勾选")
            hooks = real_hooks(
                cfg, logger, session, humanizer, entry_page=page, store=store, pool=pool, me=me,
                rec_on=rec_on, dry_run=dry_run,
                session_box=box,
                callbacks={
                    "on_captcha": on_captcha,
                    "on_captcha_kind": on_captcha_kind,
                    "on_page": on_page,
                    "on_captcha_passed": on_captcha_passed,
                    "on_captcha_wait": on_captcha_wait,
                    "on_captcha_timeout": on_captcha_timeout,
                    "on_comment_posted": on_comment_posted,
                },
            )
            # ★ v1.0.11：长循环保护 —— 这个模式**跑完之前绝不允许**批处理层关窗
            #   （用户报的"窗口被关了，循环还在死页面上跑"就是这么来的：
            #    new_works 只有 1 个目标却要跑很久，批处理按"目标数算完"就 release）。
            from . import session_reuse as _sr

            def _protect(_box=box, _tok=protect_token):
                _tok["token"] = _sr.protect_session(
                    _box.get("session"), NEW_WORKS_MODE_LABEL, logger
                )
                return _tok["token"]

            def _unprotect(_tok=protect_token):
                _sr.unprotect_session(_tok.get("token") or "", logger)
                _tok["token"] = ""

            hooks.protect = _protect
            hooks.unprotect = _unprotect
            # ★ v1.0.12：重开节流/熔断 + 存活判定器都挂到同一个 guard 上，
            #   看门狗靠它判断"连接还在但探测失败多久 / 有没有正在恢复"（**绝不反复开关**）
            try:
                if hooks.recovery is None:
                    hooks.recovery = _alive_mod.Recovery(
                        logger, mode_label=NEW_WORKS_MODE_LABEL, noun=RECOVER_NOUN,
                        liveness=hooks.liveness, governor=governor,
                    )
                else:
                    hooks.recovery.liveness = hooks.liveness
                    hooks.recovery.governor = governor
                if hooks.recovery.governor is not governor:
                    # 注入的 Recovery 已经被换成别的（理论上不会）→ 日志说明，避免"看不见节流"
                    logger.debug("Recovery 自带 governor，本次沿用它的节流参数")
                watchdog.liveness = hooks.liveness
                watchdog.recovery_guard = hooks.recovery
            except Exception as exc:  # noqa: BLE001
                logger.debug("挂存活判定/节流到看门狗失败（忽略）：%s", exc)
            watchdog.start()           # ★ v1.0.11：长循环期间挂上卡死看门狗
            stats = run_new_works_loop(
                cfg, logger, tgt_list, stop_token=stop_token, hooks=hooks, dry_run=dry_run,
                state_file=state_file,
            )
            code = 1 if int(stats.get("failed") or 0) > 0 else 0
            # ★ v1.0.11：恢复连续失败 3 次 → 干净结束（**不算"被停止"**，退出码也不变 130）
            if stats.get("recover_failed"):
                logger.warning(
                    "浏览器恢复失败的收尾：本次%s（退出码按普通结束处理，**不算「被停止」**）",
                    "已按有界策略干净结束",
                )
            try:
                cur_sess = box.get("session") or session
                n_closed = cur_sess.close_extra_pages()
                if n_closed:
                    logger.info("任务结束：已关闭多余的标签页（共 %d 个）", n_closed)
            except Exception as exc:  # noqa: BLE001
                logger.debug("关闭额外标签页失败（忽略）：%s", exc)
            # ★ v1.0.11：模式真的结束了 → 解除保护，这里关掉窗口（close_by 证据由
            #   session_reuse 统一写；长循环里重开过就用**最新的**那个会话收尾）
            try:
                _unprotect()
                _sr.release(box.get("session") or session, keep=False, logger=logger,
                            reason="「只盯新作品」模式结束", close_by="new_works_end")
            except Exception as exc:  # noqa: BLE001
                logger.debug("收尾关闭浏览器窗口失败（忽略）：%s", exc)
    except KeyboardInterrupt:
        logger.warning("收到 Ctrl+C，已停止。")
        return 130
    except Exception as exc:  # noqa: BLE001
        if _is_abort(exc):
            logger.warning("已按「停止运行」中断。")
            return 130
        logger.exception("新作品模式运行出错：%s", exc)
        return 1
    finally:
        try:
            watchdog.stop()
        except Exception:  # noqa: BLE001
            pass
        # 无论怎么退出都要解除"长循环保护"（否则窗口永远关不掉）
        try:
            from . import session_reuse as _sr2

            _sr2.unprotect_session(protect_token.get("token") or "", logger)
        except Exception:  # noqa: BLE001
            pass
    return code


def _normalize_targets(targets: list | None, cfg=None) -> list[str]:
    """把控制台/智能体给的目标整理成"查询串"列表（抖音号 / 主页链接 / 昵称都行）。

    · targets 是 list[dict]（{"source","query"}）→ 取 query；
    · targets 是 list[str] → 原样；
    · targets 为空 → 退回 cfg.target.query（单个目标）。
    """
    out: list[str] = []
    for t in targets or []:
        if isinstance(t, dict):
            q = str(t.get("query") or "").strip()
        else:
            q = str(t or "").strip()
        if q and q not in out:
            out.append(q)
    if not out:
        try:
            q = str(getattr(getattr(cfg, "target", None), "query", "") or "").strip()
            if q:
                out.append(q)
        except Exception:  # noqa: BLE001
            pass
    return out
