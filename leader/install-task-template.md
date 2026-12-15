# 领队安装单模板（添加领队后自动派发）

占位符由后端在派发时替换：`{{MUSEHUB_URL}}`、`{{CODE}}`（一次性口令）、
`{{PACKAGE_PATH}}`（配置包在本机可达的位置，或包的下载方式说明）。
口令只出现在这条安装单里，用后即失效；不要把口令写进任何汇报或文件。

---

你来当领队，负责给技师派活、收回单、交付文件。先把领队配置装好：

配置包在 {{PACKAGE_PATH}}，里面有 README 和 install.py。运行：

    python3 {{PACKAGE_PATH}}/install.py --musehub-url {{MUSEHUB_URL}} --code={{CODE}}

它会凭口令换回配置和 send key，装到你 workspace 的 pmo 目录：
账本、派单规则、回单监听和超时唤醒两个 hook、取文件核对工具。
装完它会自己做健康检查并回传确认，后台会显示已配置。

装好后按 README 把两个 hook 注册启用，再读一遍装好的
dispatch-rules.md，之后派单收单都按那份规则来：派单一句短自然话、
不带暗号；回单按人匹配，确认和进度不结单；文件先汇报、传完再取；
超时先唤醒再重派。默认不装任何 dashboard 同步，不用管天上人间。

访问只走安装单和 bootstrap 下发的公网 HTTPS 地址，不要自行
改地址，也不要加任何隧道代理。

如果 install.py 报错，把报错原样告诉我，不要自己改配置或密钥文件，
也不要把口令和 send key 发出来。
