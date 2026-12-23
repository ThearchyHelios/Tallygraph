# Windows 上的 AgentLab 与 PostgreSQL

适用于 Docker Desktop 的 Linux 容器和离线包 `__AGENTLAB_VERSION__`（linux/amd64）。请在 **Windows PowerShell** 中进入已完整解压的目录。脚本使用本机 Docker Desktop，不需要在 Windows 或 WSL 里另装 Python、PostgreSQL，也不需要开放数据库端口。使用组织允许的脚本执行方式。

## 升级现有 SQLite 站点

先确认当前 Docker 上下文指向现场电脑。找到旧版应用容器名，以下用 `agentlab` 举例。保留旧容器和原离线包。确认没有其他客户端、定时任务或容器正在写旧目录，待运行中的分析结束，安排停机并保留独立备份。为新卷、两个数据库的临时快照和镜像留出足够磁盘空间。

```powershell
docker context show
docker ps -a --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}'
docker inspect --format '{{json .Mounts}}' agentlab
.\deploy.ps1 CheckPackage
.\deploy.ps1 Migrate -FromContainer agentlab
.\deploy.ps1 Check
```

旧容器须持久存在，且只有一个挂载，目标为 `/data`。支持 Docker 卷和 WSL 绑定目录。即使目录位于 `\\wsl.localhost\Ubuntu-24.04\home\<用户名>\agentlab_data`，也只传容器名。保持对应 WSL 发行版及 Docker Desktop 集成可用。不要把这个目录传给 PostgreSQL，也不要移动里面的文件。

如果原来用环境变量设置了密钥或自定义配置，给 Migrate 加上 `-EnvFile C:\AgentLab\runtime.env`。仅填写原有应用设置，每行一个 `AGENTLAB_NAME=value`，使用 UTF-8 无 BOM，无引号。保管好此文件，禁止上传或贴到日志中。使用原目录自动生成的密钥时，保持该项未设置。

脚本先校验并导入离线镜像，再启动独立的 PostgreSQL。准备好后停止旧应用，只读挂载旧目录，迁移业务数据和运行断点，复制附件、密钥和工作区。迁移失败时保留新卷供排查，并尝试恢复原先运行的旧容器。排查后请使用新的 `-Instance` 重试，不要删除原始目录或直接复用半成品卷。

## 验收和日常操作

默认实例名为 `agentlab-pg`，仅在本机发布 `http://127.0.0.1:18080/modeling`。端口被其他程序占用时，安装或迁移时指定 `-Port 18081`。使用自定义实例名后，后续命令都要加同一个 `-Instance`。

- 检查脚本显示应用库和断点库均为 PostgreSQL。打开原建模空间，核对数据源、表、字段、规范、历史答复和附件，完成一次保存、重启、重新打开。
- 现场连接 Cisco Secure Client 后，单独检查原 Oracle 连接和字段同步。业务源仍在 Oracle。PostgreSQL 保存 AgentLab 自己的记录和运行断点。数据库自检无法验证 VPN 或 Oracle 权限。
- 仅全新部署才执行 `.\deploy.ps1 Install`。已经有数据时先执行 Migrate。其他操作有 `Start`、`Stop`、`Restart`、`Check`。
- 验收失败需要回到原版时执行 `.\deploy.ps1 Rollback`。这会停下新站点，启动保留的旧容器。切换后在 PostgreSQL 新增或修改的记录仅保存在新卷中，无法自动合并到旧版。两套服务不要同时写入。

## 备份、恢复和下一次升级

在原离线包的目录中执行下列命令。备份过程会短暂停止应用，数据库保持运行，完成后默认恢复服务。选择一个新的本地目录，不要放进旧站点的数据目录。

```powershell
.\deploy.ps1 Backup -BackupDir 'D:\AgentLabBackups\site-01'
.\deploy.ps1 VerifyBackup -BackupDir 'D:\AgentLabBackups\site-01'
```

请整目录保管 `agentlab.dump`、`data.tar`、`manifest.json`、`runtime.json`。其中含有业务数据、工作区和可能的本地加密密钥。限制访问权限，不要通过聊天或邮件发送。若原来使用了 `-EnvFile`，需另外安全保存原文件，恢复时提供相同文件。仅从可信来源恢复，校验和用来发现损坏和混用。

恢复演练或升级前，确认旧服务已停止，避免两边重复执行计划任务。升级时也可以在原包执行 Backup 时加 `-LeaveStopped`，成功后应用和库将保持停止。使用目标版本的离线包进入解压目录，在新的实例名下恢复。恢复不会覆盖原站点。

```powershell
.\deploy.ps1 Restore -BackupDir 'D:\AgentLabBackups\site-01' -Instance agentlab-restored -Port 18081
.\deploy.ps1 Check -Instance agentlab-restored
```

恢复后用同样的建模流程验收。若要改回原 PostgreSQL 实例，先 Stop 新实例，再从原包 Start 原实例。单独还原的站点没有关联旧 SQLite 容器，不能执行 Rollback。
