# task-residue-cleanup
回收 WorkBuddy / CodeBuddy 中「已删除的对话」在磁盘上留下的残留数据：会话索引、改动详情、产物索引、日期工作区目录与沙箱日志。以 workbuddy.db 的 sessions.deleted_at 为唯一判据，默认 dry-run 只出报告，用户最初输入的素材始终保留。
