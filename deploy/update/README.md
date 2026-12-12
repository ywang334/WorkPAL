# WorkPAL 离线增量升级 0.1.0 → 0.1.1

适用于 Linux x86-64 独立部署。使用原运行账号，在安装目录外解压。以下假设原安装目录为 `~/WorkPAL`。升级和回退时建议至少预留 3 GB 可用空间。

## 升级

在压缩包所在目录执行。第二条命令可选，只显示现场修改过的配置字段名，不写入文件。

```bash
tar -xzf WorkPAL-0.1.0-to-0.1.1-linux-amd64.tar.gz
./WorkPAL-update/install.sh ~/WorkPAL preview
```

等待当前任务结束。使用 systemd 用户服务时依次执行。

```bash
systemctl --user stop workpal
./WorkPAL-update/install.sh ~/WorkPAL
~/WorkPAL/run --version
systemctl --user start workpal
```

前台运行时，在原窗口按 Ctrl+C 停服，运行上面的安装和版本命令，然后用 `~/WorkPAL/run serve` 启动。看到 `WorkPAL 0.1.1` 后刷新浏览器。无需重建管理员。

## 配置与数据

安装器通过旧程序文件识别对应的 0.1.0 出厂配置，与现场的 `workpal.json` 逐字段比较。现场改动优先，未改字段用 0.1.1 默认值，新项自动补齐。模型服务按 `id` 匹配，保留现场列表和顺序。网段等其他数组按整项迁移。账号、会话、上传文件和用户目录保持原样。

原配置和被替换的程序保存在安装目录的 `.backup-0.1.0-to-0.1.1`。其中 `changed-fields.json` 仅列出差异字段路径。备份内的配置含现场密钥，请妥善保管。

工具推荐数量和恢复步数由 `office_limits.tool_suggestions`、`office_limits.recovery_steps` 控制，默认分别为 5 和 4。隔离运行 Python 由 `code_execution.enabled` 控制，默认开启。模型和其他参数见安装目录的 README.md。

启用代码执行时，安装后会自动自检。若提示已安装但自检失败，先检查非特权用户命名空间、seccomp 和挂载权限，再运行 `~/WorkPAL/run check-code`。自检失败时可启动其他办公功能，无法使用依赖隔离环境的工具。

## 回退

停服后，在解压目录的上一级执行，再按原方式启动。

```bash
./WorkPAL-update/install.sh ~/WorkPAL rollback
```

回退会还原原程序和原配置，保留升级后再次修改的配置值。回退成功后会清除本次升级备份。
