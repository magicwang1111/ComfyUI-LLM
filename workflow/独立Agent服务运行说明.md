# 独立 Agent 服务

实现入口：`agent_service.py`。代码在 LLM 插件目录内独立运行，不启动另一个 ComfyUI，不在插件导入时自动启动。

## 启动

同时更新 ComfyUI-LLM 和 ComfyUI-Account-Manager，重启使用这些插件的 ComfyUI 实例，然后单独启动服务。Account Manager 必须已启用分布式队列；首版要求编排服务与这些实例在同一台机器，共享输入、输出和插件路径。

Windows，在插件目录执行：

```powershell
.\start_agent_service.ps1 -Port 8195 -BaseUrl http://127.0.0.1:8180
```

需要指定 Python 时追加 `-Python D:\miniconda3\envs\comfyui\python.exe`。默认优先使用插件的 `.agent_env`，依赖沿用 `requirements-agent.txt`。

Linux：

```bash
bash start_agent_service.sh --port 8195 --base-url http://127.0.0.1:8180
```

`--port` 是新增服务的本地健康检查端口，默认 **8195**，程序拒绝使用 **8180–8190**。`--base-url` 是已有 Account Manager 的访问地址，不是新增监听端口；按实际入口修改。访问 `http://127.0.0.1:8195` 可以查看连接状态及本进程正在处理的任务数。先绑定端口再领取任务，端口占用会直接报错退出。

默认使用 `--task-backend local`。独立服务通过 `AgentTaskStore` 领取任务、续约、检查取消状态、保存进度和结果。`--base-url` 仍用于子任务提交和查询。访问 `http://127.0.0.1:8195/health`，确认 `task_backend` 为 `local`。健康状态反映任务存储的连通性，子任务接口需单独检查。

本地模式要求 Account Manager 已初始化任务库和用户库。服务需读写同一个任务库，读取用户库，并使用与 Account Manager 一致的 JWT 签名配置。如果通过环境变量指定签名密钥，两个进程要使用相同的配置。请限制服务账号和密钥文件的访问权限。独立 Python 环境请更新 `requirements-agent.txt` 中的依赖。

要回退到原来的签名 HTTP 接口，等活动任务结束后用 `python agent_service.py --task-backend http` 启动，保留原端口、入口及内存参数。该模式使用 `scheduler_secret_file` 配置。单独传入 `--secret-file PATH` 时默认使用 HTTP。服务不会在任务执行中自动切换后端。

启动脚本持续运行，关闭它会停止本地 Agent 执行。生产环境应由已有的进程管理器守护此命令，并将输出写入服务日志。只需启动一份；意外启动多份时数据库仍统一执行并发限制。

## 前端使用

新增节点类型 **`ComfyUI-LLM Agent Task`（独立 Agent 任务）**。参数与原 Agent 节点相同，可以连接上游图片。执行时将输入落盘并提交独立任务，立即输出 `task_id`，释放当前 ComfyUI 执行位置。

节点内每 3 秒查询一次任务状态和增量日志，展示视频子任务的排队/执行状态。完成后显示文本、费用、图片和视频预览；支持取消、任务历史，以及恢复已有视频/交付。页面关闭不取消任务。工作流保存的节点属性包含任务 ID；若刷新前尚未保存，可通过“任务历史”重新选择任务。

新节点输出的是任务 ID，不能连接到要求最终 `IMAGE` 或 `VIDEO` 的旧下游节点。首版通过节点面板交付结果，TikTok 视频归档和数据库回填由后台完成。其他后处理应使用已完成文件另起工作流。

`ComfyUI-LLM Agent SDK` 现已接入独立服务，保留 `images / text / video` 输出及原有连线。启用 Account Manager 分布式队列后，SDK 保存输入并暂停原工作流，释放实例；8195 完成任务后，原工作流自动入队，从检查点恢复并输出结果。等待中的任务显示在队列和节点面板中，可以取消。

这项功能需要**同时更新 ComfyUI 核心、Account Manager、LLM 插件，并重启全部工作实例和 8195 服务**。核心提供通用检查点接口，调度和存储由 Account Manager 管理。不能只更新 LLM 插件。未启用分布式队列的独立 ComfyUI 仍按原方式运行 SDK。

检查点支持普通节点图中的图片/蒙版/音频张量、文本、数值、容器及文件型视频（保留裁剪参数）。动态展开子图、模型对象等未支持的中间结果会明确报错；尚未领取的 Agent 不会开始生成。检查点写在 Account Manager 的 `workflow_checkpoints/`，需要足够磁盘空间；整个工作流成功后自动清理，失败时保留用于排查。检查点丢失时停止恢复，避免重跑已完成节点。

Agent 失联或工具中断时，原工作流保持等待，节点面板显示待恢复；使用“恢复已有视频／交付”继续已保存任务。不会自动重新生成。不要删除在途检查点或任务数据库。

## 容量与数据

Account Manager `config.json` 可选设置（不填写则使用这些默认值）：

```json
{
  "agent_tasks_db": "agent_tasks.sqlite3",
  "agent_concurrency": 4,
  "agent_concurrency_per_user": 2,
  "agent_pending_per_user": 20
}
```

Agent 等待视频期间占一个独立 Agent 并发额度，不占 ComfyUI 实例。视频执行继续遵守现有调度器的实例、资源类型和账户限制。4 个视频实例全忙时，新视频正常入队。

任务、租约、日志、子任务关联和结果保存在 Account Manager 的 SQLite 数据库中。服务每 5 秒续约，租约 90 秒；连续超过 60 秒未能续约时停止 Agent，避免失联后继续操作。任务凭据只传入子进程环境，绑定 owner、任务和租约；任务结束后失效。

Linux 内存较紧张时，可以追加 `--min-available-memory-mb 3072`：系统可用内存不足 3 GiB 时暂停领取新任务，已有任务继续执行；健康接口显示 `waiting_for_memory`，内存恢复后自动继续。默认值 0 表示不启用此项。

仓库提供 `comfyui-agent.service.example`，示例将独立服务及其所有子进程合计限制为 `MemoryHigh=2G`、`MemoryMax=3G`、`CPUQuota=200%` 和 `TasksMax=256`。按实际 Python 和插件路径调整后交给 systemd 管理。超过内存硬上限可能终止该组 Agent，任务将通过租约进入待恢复状态；它不限制独立运行的 ComfyUI 视频实例。并发数仍需在 Account Manager 配置，内存上限不能替代并发限制。

## 中断与恢复

- 正常取消会停止 Agent 及其本地子进程，移除尚未执行的视频，并向已运行视频发送定向中断请求。供应商已接受的视频可能继续运行和计费，面板继续展示其实际状态。
- Agent 已完成、交付前中断：保存的结果检查点可恢复交付，不再运行模型或生成视频。后台确认进入交付阶段后，服务重启会自动接管交付。
- 视频已经提交、Agent 中断：任务标记“待恢复”；点击“恢复已有视频／交付”，仅恢复已绑定 TikTok 视频的查询、下载和回填。使用原脚本、文案和视频任务 ID，不提交新视频。
- 模型或工具在其他步骤中断：保留事件和产物，标记待恢复。首版不恢复任意 Agent 对话中间状态，也不会自动重新执行可能付费的操作。
- 服务器已入队但提交响应丢失：服务端预先记录的子任务 UUID 可关联已有任务。相同 `client_id` 的重复提交不会生成第二条任务；无法确认入队结果时返回冲突，要求核对。
- 数据库回填使用现有持久投递机制；面板会提示待投递和交付警告。生成完成不代表人工审核或发布完成。

更新或回退前先停止新提交，等待在途任务结束，或明确取消并核对仍在运行的视频。不要删除任务数据库或在途产物目录。
