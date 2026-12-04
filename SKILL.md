---
name: task-residue-cleanup
display_name: "清理删除任务残留"
display_name_en: "Deleted Task Residue Cleanup"
description: 清理「已被删除的对话」在磁盘上留下的残留数据——会话索引、改动备份、沙箱日志、工作区目录，以及仍留在工作区里的产物（用户约定：产物没被移走＝不需要）。仅处理 workbuddy.db 中 sessions.deleted_at 非空的对话；用户最初的输入素材一律保留。当用户说清理删掉的对话、删了对话但文件还在、清孤儿工作区、workbuddy 占满磁盘、清理工作区残留、session 清理、回收已删会话时使用。
description_zh: "清理已删除对话遗留的工作区目录、过程文件与产物，保留对话最初输入的素材"
description_en: "Clean up workspace folders, intermediate files and artifacts left behind by deleted conversations, while keeping the original input files."
agent_created: true
visibility: "public"
---

# 清理删除任务残留

用户删掉一个对话后，WorkBuddy 只删了会话工作区，**下面这些东西会留在磁盘上**：
会话改动索引、改动详情、产物索引、日期工作区目录（`YYYY-MM-DD-HH-mm-ss`）、沙箱日志。
本 skill 精确识别「用户主动删除的对话」，只回收这些对话的残留。

## 何时使用

- 「把我删掉的对话留下的垃圾清掉」「删了对话但文件还在」「清一下孤儿工作区」
- 「WorkBuddy 占满磁盘了」「清理工作区残留」「session 清理」
- 定期维护（可配月度 automation）

## 核心判据

**唯一的权威标记是 `sessions.deleted_at` 非空**，不要去猜"哪个目录没人用了"。

程序删对话时会自动删 `workspace/sessions/{id}`，但**不会删** `changes-index`、`changes-detail`、`artifact-index`，也不会删 `cwd` 日期工作区——这些才是回收目标。

## 数据目录自动探测

脚本不写死路径。按以下优先级找数据根，命中即用（`junction`/`symlink` 会解析到真实路径，按真实路径去重）：

| 优先级 | 来源 |
|---|---|
| 1 | `--data-dir <目录>`（可多次，显式覆盖） |
| 2 | 环境变量 `WB_DATA_DIR` / `WORKBUDDY_DATA_DIR` / `WORKBUDDY_HOME` |
| 3 | 默认 `~/.workbuddy`（国内版）、`~/.workbuddy-ai`（国际版） |
| 4 | 用户目录、`%APPDATA%`、`%LOCALAPPDATA%` 下含 workbuddy/codebuddy 的目录（浅层扫描） |

每个候选都要通过校验才算数：目录下有 `workbuddy.db`、库里有 `sessions` 表、表里有 `deleted_at` 列。

版本差异也由此兜住：**缺 `deleted_at` 的旧库会被识别并跳过**，不会误判成全都要删。

排查用：

```bash
python "<skill_dir>/scripts/cleanup.py" --list-dirs
```

输出会标明每个目录是**国内版还是国际版**、来自哪条规则、以及是否由链接解析而来。

## 执行流程

### 1. 先预览（默认，不删任何东西）

```bash
python "<skill_dir>/scripts/cleanup.py" --edition both
```

### 2. 读报告，重点看四处

报告写在 `<skill_dir>/reports/cleanup-<时间戳>.md`：

| 标记 | 含义 | 处理 |
|---|---|---|
| `- 删` | 过程文件，将删除 | 核对路径 |
| `★ 产物` | 该对话的产出物，**也会删** | 出预览时让用户过一眼 |
| `+ 留` | 你的资料/项目（会话前就存在） | 不动 |
| `? 待定` | 无法判定，默认保留 | 需要时问用户 |
| `! 跳过` | 整目录不动 | 通常是用户的项目/skill 目录，正确 |

### 3. 确认后执行

```bash
python "<skill_dir>/scripts/cleanup.py" --edition both --apply
```

F 盘等**没有回收站**的盘会被跳过并提示，确认要删再加 `--force-permanent`。

### 4. 执行后会自动生成「清理记录」

`reports/cleanup-<时间戳>.md`，内容包括：

- **可还原性**：明确区分「移入回收站、可还原」与「永久删除、不可还原」，并列出涉及的盘符
- **明细表**：每项的大小 / 文件数 / 路径 / 类型 / 结果
- **未能清理的目录**：附原因与处置建议（占用 → 关程序重试；目录项损坏 → `chkdsk X: /f`）
- **如何还原**：回收站还原步骤
- **未清理的内容（有意保留）**：素材、被其他对话占用的工作区，逐条列出原因

两个关键保证：

1. **结果以磁盘实测为准**——不采信删除函数的返回值（底层接口会假报错）
2. **可还原性靠解析回收站 `$I` 元数据反查**——不能按文件名匹配，Windows 会把回收站条目改名成 `$R1D0M0Y` 这类短名

### 4. 顺带清沙箱日志（可选）

沙箱日志按日期分目录、**不按会话**，无法归属到某个对话，需要单独按天数清：

```bash
python "<skill_dir>/scripts/cleanup.py" --sandbox-logs-days 7 --apply
```

## 用户的取舍约定（核心，别搞反）

**产物还留在工作区 = 用户不需要了。** 有用的东西用户会自己存到别处，留在工作区的产物视同过期。

所以：产物**要删**，但要在报告里用 `★ 产物` 单独标注，出预览时提醒用户核对——毕竟删错了不一定能找回（F 盘无回收站）。

## 绝不删除的几类（脚本已硬编码保护）

1. **会话工作区之外的一切** —— 你从桌面、写作目录等 workbuddy 目录之外拖进来的素材原件，
   **不会被复制进会话工作区**，它就待在原地，脚本只扫工作区内部，所以天然安全。
   同理，`present_files` 搬出去的成品也在工作区之外，一概不动。
2. **会话开始前就存在的东西** —— 时间点早于会话创建的条目（外部 clone 的项目、你预先放好的资料）一律保留
3. **用户自己的项目目录** —— 工作区里带 `README` / `package.json` / `.git` 等标志的目录，**整目录跳过**，不拆不删
4. **非会话目录** —— `cwd` 的 basename 不匹配 `YYYY-MM-DD-HH-mm-ss` 的一律跳过
5. **共享工作区** —— 该 `cwd` 若仍被任何未删除对话引用，整个跳过

### 工作区内部怎么判

| 条目 | 判定 | 处理 |
|---|---|---|
| `.tmp` `.log` `__pycache__` `nul` 等垃圾 | 过程垃圾 | 删 |
| `.workbuddy` `.codebuddy` 等内部目录 | 过程垃圾 | 删 |
| 在产物索引里 | `★ 产物` | 删（标注供核对） |
| **会话期间生成、且不在产物索引里**（AI 中间脚本、临时下载） | 过程文件 | 删 |
| 会话开始前就存在 | 你的资料/项目 | 保留 |
| 你的项目目录（有 README / package.json / .git） | 你的项目 | **整目录跳过** |

> 判定依据是**文件的来源与归属**，不是时间早晚。早期版本用「早于会话 1 小时 = 素材」，
> 既会误伤你刚建的文件，又会让外部 clone 的项目永远清不掉——已废弃。

另外还有两道安全机制：

- **共享工作区保护**：该 `cwd` 若仍被任何未删除对话引用，整个跳过
- **空目录整删**：`cwd` 里没有要保留的东西时，连目录本身一起删，不留空壳

## 参数说明

| 参数 | 作用 |
|---|---|
| `--data-dir DIR` | 显式指定数据目录（可多次），用于数据目录被挪走/改名的情况 |
| `--list-dirs` | 只探测并列出数据目录，排查"找不到数据"时用 |
| `--apply` | 真正删除；不加则只预览 |
| `--aggressive` | 把"待定"文件也删（默认保留）。**先预览确认再开** |
| `--edition cn\|ai\|both` | 只清国内版 / 国际版 / 两个都清 |
| `--force-permanent` | 允许永久删除无回收站盘上的内容（不可还原） |
| `--sandbox-logs-days N` | 附带清理 N 天前的沙箱日志目录 |
| `--purge-index` | 连 artifact-index 一起删（默认保留） |
| `--json` | 机器可读输出，便于 automation 串联 |

## 注意事项

- 脚本以只读方式打开 db（`mode=ro`），**WorkBuddy 运行中也能跑**
- 跨平台：Windows 走 `SHFileOperationW` 进回收站；macOS 移到 `~/.Trash`；Linux 移到 `~/.local/share/Trash/files`
- Windows 上**没有回收站的盘（常见于移动盘/部分数据盘）默认跳过**，需显式加 `--force-permanent`，否则永不永久删除
- 每次运行都会在 `reports/` 留一份完整清单，删了也能查到删了什么
- 不要手工删 `settings.json`、`sandbox.orderedRules`、`blobs/`（按 hash 存储，跨会话共享，无法按会话回收）
- 若用户报告"删了对话空间没变小"，先跑预览看 `可回收` 数字——多数会话的工作区本来就是空的，回收量可能只有几十 MB，属正常
- 只依赖 `workbuddy.db` 的 `sessions` 表结构，不依赖客户端版本号，升级后一般无需改动
