# 公牛充电桩 HA 集成（云端密钥中转）

手机号 + 短信验证码登录公牛云，自动换出 BLE AES key 并推送到桩旁的 ESPHome BLE 节点，
从而在任何账号下都能读到充电桩的实时数据（电压/电流/功率/电量/温度）。

> 本项目逆向自公牛官方 App **MosHome**（公牛智能居家）的云端接口与 BLE 协议。
> 登录账号即 MosHome 注册账号，本集成与之共用同一套云端服务，属于非官方的第三方接入。
> 本项目与公牛（BULL）官方无任何关联，仅供个人学习与研究使用。

**架构**：HA 只做云端/中转；BLE 读取仍由桩旁的 ESPHome 节点完成。
节点硬件不限于特定板型——任意支持 BLE 的 ESP32 系列开发板均可（ESP32 / C3 / C5 / C6 / S3 等），
本项目使用 ESP32-C3 仅为示例。

**实测成功的桩**：公牛 **D3-B32EC** 交流充电桩（7kW / 32A 单相，4m 箱装线缆，pid=354，
BLE 走 SigMesh 协议）。同系列/同 BLE 方案的型号理论上通用；其它型号（如带 Wi-Fi/4G 的版本）
云端接口可能一致，但 BLE 侧协议未验证，欢迎反馈实测结果。

```
[HA 集成]  手机号+验证码 → token → confirmRandom ─┐
                                                  ├─ 节点用 random 握手 → cipher
           confirmDevice(random,cipher) → key ←──┘
                                  ↓ esphome service: bull_set_key
[ESPHome 节点]  用新 key 解密 BLE 0x0209 → 9 个传感器实体 → HA
```

---

## 一、文件清单

```
bull-ha-integration/
├── 完整流程梳理.md                        # 原理 + 换账号 SOP（先看这个）
├── README.md                              # 本文
├── custom_components/bull_charger_cloud/ # HA 集成
│   ├── __init__.py                        # 入口 + refresh_key 服务编排
│   ├── api.py                             # 云端 API（签名/登录/换key）
│   ├── config_flow.py                     # 手机号→验证码→选桩
│   ├── sensor.py / button.py              # 状态传感器 + 重新获取按钮
│   ├── const.py / manifest.json
│   ├── services.yaml
│   ├── brand/                             # 图标（HA 品牌资源）
│   └── translations/{zh-Hans,en}.json
└── tools/bull_fetch.py                    # 独立命令行取数工具（换账号验证用）
```

**配套仓库**：[bull-c3-esphome](https://github.com/15158193831/bull-c3-esphome) —— 桩旁 ESPHome BLE 节点固件。

## 二、安装

### 1. ESPHome 固件（桩旁 BLE 节点）

> 固件已单独开源：**[bull-c3-esphome](https://github.com/15158193831/bull-c3-esphome)**，
> 含完整 README、`secrets.yaml.example` 与烧录说明，建议直接按该仓库操作。

硬件要求：任意支持 BLE 的 ESP32 系列开发板（ESP32 / C3 / C5 / C6 / S3 等，本项目示例用 ESP32-C3）。
`components/bull_charger` 自定义组件与板型无关，换板只需对应改 YAML 里的
`esp32:`/`board:`/BLE 引脚等平台配置，组件代码原样复用。

改造内容（相对原始读数固件）新增：
- `api.actions`: `bull_set_key(key_hex, iv)`、`bull_get_cipher(random)`
- `text_sensor`: `Auth Cipher`（entity id 形如 `text_sensor.bull_c3_auth_cipher`，随节点命名）
- key/IV 支持运行时替换（默认仍是缓存的有效值，向后兼容）

```bash
cd bull-c3-esphome
esphome compile bull-c3.yaml       # 已验证 EXIT=0
# 烧录（按需）：USB 或 OTA 更新节点固件，使其暴露上述 action
```
> ⚠️ 节点上的旧固件（固定 key）也能正常读数；只有想让 HA 能远程换 key 时才需要烧录这个新固件。

### 2. HA 集成

**方式 A — HACS / Marketplace 安装（推荐）**：
- HA 2026.11+：设置 → Marketplace → 右下角 → 从链接添加 → 粘贴本仓库 URL → 安装 → 重启 HA
- HA 2026.10 及以下：安装 HACS → 自定义仓库 → 粘贴本仓库 URL → 安装 → 重启 HA

**方式 B — 手动复制**：

```bash
# 复制集成目录到 HA 配置目录
cp -r custom_components/bull_charger_cloud <HA配置目录>/custom_components/
# 重启 HA → 设置 → 设备与服务 → 添加集成 → 搜索 "公牛充电桩云端密钥"
```

依赖：`cryptography`（manifest 已声明，HA 会自动安装）、`aiohttp`（HA 自带）。

## 三、配置（输入手机号 + 验证码）

前提：桩已在公牛官方 App **MosHome**（公牛智能居家）中完成添加并正常工作。

1. 添加集成，填 **手机号**（即 MosHome 登录手机号，11 位）→ 下一步
2. 云端发短信 → 填收到的 **验证码** → 下一步
3. 选择充电桩（自动列出账号下的设备）→ 选择要绑定的 ESPHome 节点 → 完成

集成会保存 token/device 信息，并创建：
- 传感器：`BLE 密钥状态`、`上次获取密钥时间`、`云端错误`
- 按钮：`重新获取 BLE 密钥`
- 服务：`bull_charger_cloud.refresh_key`

## 四、换账号 / key 失效时怎么办

**最简路径（推荐，key 与账号无关）**：
key 只取决于桩内置密钥 + 自选 random，**不随账号变化**。所以换账号后，只要当前节点缓存的 key 仍有效，什么都不用改，照常读数。

**需要重新换 key 的场景**（桩恢复出厂/换桩/key 失效）：
1. 在 HA 点按钮 `重新获取 BLE 密钥`，或调用服务：
   ```yaml
   service: bull_charger_cloud.refresh_key
   data:
     esphome_node: bull_c3
   ```
   集成会自动：confirmRandom → 让节点握手拿 cipher → confirmDevice 换 key → 推给节点。
2. 若节点固件的 action 尚未部署，用独立脚本在桩旁补 cipher：
   ```bash
   python3 tools/bull_fetch.py --mobile 13800138000 --code <验证码> \
       --ble-serial /dev/cu.wchusbserial140
   ```
   脚本会打印 `BLE KEY` 和 `IV`，填进节点固件常量重烧，或用 `bull_set_key` action 推送。

## 五、验证状态（2026-12-08）

实测设备：公牛 D3-B32EC 交流充电桩（防伪二维码解码确认型号，7kW/32A 单相，4m 箱装，SigMesh）。

| 项 | 状态 |
|---|---|
| 验证码加密（AES-CBC）| ✅ HAR 实测还原手机号/验证码 |
| x-ca 签名 + 接口连通 | ✅ 云端接口连通，签名被服务端接受 |
| confirmRandom/confirmDevice | ✅ 换 key 成功 |
| C3 动态 key/IV 改造 + OTA | ✅ 编译通过并 OTA 到桩旁节点 |
| HA 集成部署 | ✅ 已装入 HA 容器，config entry `loaded`，重启无 ERROR |
| 整套闭环 E2E | ✅ 手机号+验证码 → 选桩+绑节点 → `refresh_key` 换出 key 并推送 C3 → 读数正常 |
| 多桩隔离 | ✅ `esphome_node` / `dn` 定向刷新；每桩一个 entry，各自绑定自己的节点 |

## 六、已知问题（重要）

### 1. BLE 单连接冲突：ESPHome 设备连上后官方 App 连不上桩

桩端 BLE **只支持单连接**。ESPHome 节点保持与桩的 BLE 连接期间，MosHome App 无法再连接桩（表现为搜索/连接失败），**只有断开 ESPHome 设备电源**（释放 BLE 连接）后 App 才能恢复连接。

缓解方式：
- 需要用 App 做配置/检测/固件升级时，先给节点断电，操作完再上电（节点会自动重连并沿用 NVS 缓存的 key）。
- 本集成日常只读数据不受影响——读数走节点持有的 BLE 连接，不需要 App 参与。

### 2. 无感充电随连接者变化：ESPHome 节点连着就等于"即插即充"

桩的无感启动充电**只认当前 BLE 连接方**。节点长期连接时，插枪即充的判定挂在节点头上——表现为"只要 ESPHome 设备连着桩，插枪就自动开始充电"，此时 App 侧的无感授权被绕过。

缓解方式：
- 若不希望插枪自动充电，需要节点在非读取窗口主动断开 BLE（该行为暂未实现，见下方待办）。
- 若正需要即插即充，这反而是个"特性"：无需 App 配对也能实现插枪即充。

> 两者的根源相同：桩 BLE 单连接 + 无感充电只认当前连接方。后续计划给节点固件增加"读取窗口外主动断开 BLE"的调度，以让出连接给 App 并避免意外自动充电。

## 七、安全

- 只读：不发任何启动充电命令（`0xD1` / startCharge）。
- token/key 不写日志、不明文落盘；配置条目由 HA 加密保存。
- 仅限读取自己合法持有的设备。
