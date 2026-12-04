# task-residue-cleanup · 清理删除任务残留

> 回收 WorkBuddy / CodeBuddy 中**已被删除的对话**在磁盘上留下的残留数据。
> 默认只出报告、不删任何东西；确认后才动手。

一个 WorkBuddy 技能（Skill），用于清理「用户已经删掉的对话」在工作区留下的垃圾数据：会话索引、改动备份、产物索引、日期工作区目录、沙箱日志。

---

## 解决什么问题

在 WorkBuddy 里删掉一个对话，程序只清了会话工作区（`workspace/sessions/{id}`），**下面这些东西会原封不动留在磁盘上**：

| 残留项 | 位置 | 性质 |
|---|---|---|
| 会话改动索引 | `changes-index/{session}.json` | 过程文件 |
| 改动详情 | `changes-detail/{session}/` | 过程文件 |
| 产物索引 | `artifact-index/` | 过程文件 |
| 日期工作区目录 | `cwd` = `YYYY-MM-DD-HH-mm-ss` | **占空间的大头** |
| 沙箱日志 | `logs/sandbox/{YYYYMMDD}/` | 按日期分，不按会话 |

对话删了、文件还在 —— 这就是本技能要收拾的场面。

## 核心判据

**唯一的权威标记是 `workbuddy.db` 中 `sessions.deleted_at` 非空。**

不靠"哪个目录看起来没人用了"去猜。程序删会话时会自动删 `workspace/sessions/{id}`，但**不会**删上面那些索引，也**不会**删 `cwd` 日期工作区 —— 这些才是真正的回收目标。

旧版本数据库若缺少 `deleted_at` 列，会被识别并跳过，不会误判成"全都要删"。

## 快速开始

```bash
# 0) 排查：看看脚本认到了哪些数据目录
python scripts/cleanup.py --list-dirs

# 1) 预览（默认行为，不删任何东西）
python scripts/cleanup.py --edition both

# 2) 读报告核对后再执行
python scripts/cleanup.py --edition both --apply
```

脚本会自动探测数据目录，优先级从高到低：

| 优先级 | 来源 |
|---|---|
| 1 | `--data-dir <目录>`（可多次，显式覆盖） |
| 2 | 环境变量 `WB_DATA_DIR` / `WORKBUDDY_DATA_DIR` / `WORKBUDDY_HOME` |
| 3 | 默认 `~/.workbuddy`（国内版）、`~/.workbuddy-ai`（国际版） |
| 4 | 用户目录、`%APPDATA%`、`%LOCALAPPDATA%` 下含 workbuddy/codebuddy 的目录（浅层扫描） |

`junction` / `symlink` 会解析到真实路径，按真实路径去重。每个候选目录都要通过校验（存在 `workbuddy.db`、库里有 `sessions` 表、表里有 `deleted_at` 列）才算数。

## 报告怎么读

报告写在 `<skill_dir>/reports/cleanup-<时间戳>.md`，重点看四处标记：

| 标记 | 含义 | 处理 |
|---|---|---|
| `- 删` | 过程文件，将删除 | 核对路径 |
| `★ 产物` | 该对话的产出物，**也会删** | **出预览时务必让用户过一眼** |
| `+ 留` | 用户素材（会话前就存在） | 不动 |
| `? 待定` | 无法判定，默认保留 | 需要时问用户 |
| `! 跳过` | 整目录不动 | 通常是用户的项目/skill 目录，正确 |

## 安全保证

**绝不删除的两类（脚本已硬编码保护）**

1. **用户素材** —— 修改时间早于该会话创建时间 1 小时以上的文件，视为"丢给你的最开始的文件"
2. **非会话目录** —— `cwd` 的 basename 不匹配 `YYYY-MM-DD-HH-mm-ss` 的一律跳过

**另外三道机制**

- **共享工作区保护**：该 `cwd` 若仍被任何未删除对话引用，整个跳过
- **空目录整删**：`cwd` 里没有要保留的东西时，连目录本身一起删，不留空壳
- **默认 dry-run**：不加 `--apply` 只写报告，一个字节都不删

**可还原性**

- Windows 走 `SHFileOperationW` 进回收站，**可还原**
- macOS 移到 `~/.Trash`，Linux 移到 `~/.local/share/Trash/files`
- **没有回收站的盘（常见于移动盘 / 部分数据盘）默认跳过**，需显式加 `--force-permanent` —— 这类删除**不可还原**，所以脚本不替你做决定

> 回收站条目在 Windows 上会被改名成 `$R1D0M0Y` 这类短名，因此脚本是**解析回收站 `$I` 元数据反查原始路径**，而不是按文件名匹配。

**结果以磁盘实测为准** —— 不采信删除函数的返回值（底层接口在某些情况下会假报错）。

## 用户的取舍约定

> **产物还留在工作区 = 用户不需要了。**

有用的东西用户会自己存到别处。所以产物**要删**，但在报告里用 `★ 产物` 单独标注，出预览时提醒用户核对 —— 毕竟删错了不一定能找回。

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

## 顺带清沙箱日志

沙箱日志按日期分目录、**不按会话**，无法归属到某个对话，需要单独按天数清：

```bash
python scripts/cleanup.py --sandbox-logs-days 7 --apply
```

## 清理记录

每次 `--apply` 都会在 `reports/` 留一份完整清单，内容包括：

- **可还原性**：明确区分「移入回收站、可还原」与「永久删除、不可还原」，并列出涉及的盘符
- **明细表**：每项的大小 / 文件数 / 路径 / 类型 / 结果
- **未能清理的目录**：附原因与处置建议（占用 → 关程序重试；目录项损坏 → `chkdsk X: /f`）
- **如何还原**：回收站还原步骤
- **未清理的内容（有意保留）**：素材、被其他对话占用的工作区，逐条列出原因

## 注意事项

- 脚本以**只读方式**打开 db（`mode=ro`），**WorkBuddy 运行中也能跑**
- 只依赖 `workbuddy.db` 的 `sessions` 表结构，不依赖客户端版本号，升级后一般无需改动
- 不要手工删 `settings.json`、`sandbox.orderedRules`、`blobs/`（按 hash 存储，跨会话共享，无法按会话回收）
- 若"删了对话但空间没变小"，先跑预览看「可回收」数字 —— 多数会话的工作区本来就是空的，回收量可能只有几十 MB，属正常

## 目录结构

```
task-residue-cleanup/
├── SKILL.md            # 技能说明（WorkBuddy 技能清单）
├── README.md           # 本文件
├── scripts/
│   └── cleanup.py      # 核心脚本，单文件、零第三方依赖
└── reports/            # 每次运行的清理记录（本地生成，不入库）
```

## 环境要求

- Python 3.8+（仅标准库，无第三方依赖）
- Windows / macOS / Linux 跨平台

## License

MIT
