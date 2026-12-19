# Pi 實機交接：給在 smrtbin 上執行的 coding agent

> 這份文件寫於 2026-12-13，用途是交接給在樹莓派上跑的 Claude Code。開工前**先讀 `AGENTS.md`、`CONTRIBUTING.md` 和 issue #1**，專案規則以那三份為準。本文件只描述**這台 Pi 的實際狀態**，以及接下來要優化的方向。
> 文件裡**沒有任何 token 或密碼**。需要時從下面列的檔案讀取，**不要印到對話、log、commit 或 PR 裡**。

---

## 1. 機器

| 項目 | 值 |
|---|---|
| 主機 | Raspberry Pi 4B（4GB），Raspberry Pi OS（新版，**沒有 pigpio 套件**） |
| hostname／帳號 | `smrtbin`／`justin`（repo 在 `~/Justin`） |
| 網路 | 手機熱點（IP 會變，用 `smrtbin.local`） |
| 對外網址 | `https://bin.ntnu.cc`（Cloudflare Tunnel → `localhost:8000`） |
| 後端 | Docker：`~/Justin/deploy/docker-compose.demo.yml`，容器 `deploy-backend-1`，SQLite 存在 volume `smartbin-demo-data` |

## 2. 實體配置（目前）

- **黑色圓桶**放在**秤台**上（荷重元＋HX711 在桶子下方，5 kg 平行樑）。
- 桶口蓋一塊**白色板子**當桶蓋：
  - 超音波 HC-SR04 在板子中央朝下
  - **接下來會在板子上裝相機**（往下拍投入口和桶邊地面）
  - 板子上會切一塊投入口，用 **SG90 驅動擋板**
- 麵包板在桶子前方：LCD1602、綠燈、紅燈、蜂鳴器、PIR、HX711 模組都在這裡，伺服目前還懸在麵包板旁邊。
- **已知機構問題（#60）**：擋板太重，SG90 舉不起來，要改輕（PP 瓦楞板只蓋投入口）或換 MG90S。用 `--open-angle`／`--close-angle` 對齊。

## 3. 接線與校正值（實測）

| 元件 | 腳位（BCM） | 備註 |
|---|---|---|
| HC-SR04 | Trig GPIO5（pin 29）、Echo GPIO6（pin 31，經 1k/2k 分壓） | VCC 5 V。之前「量不到」是**麵包板電源軌沒接通**，已修好 |
| HX711 | DT GPIO22（pin 15）、SCK GPIO27（pin 13）、VCC **3.3 V** | `HX711_OFFSET=-17432`、`HX711_SCALE=-368.08`（負號＝白綠線對調，正常）。**桶子換成黑桶並放上秤台後，要重新 tare** |
| LCD1602 | I²C | **位址 0x3f**（不是文件寫的 0x27），程式要加 `--lcd-addr 0x3f` |
| SG90 | GPIO18 | 沒有 pigpio → 軟體 PWM；已實作到位後停 PWM（#38），不會抖 |
| 綠／紅 LED、蜂鳴器 | GPIO23／24／25 | 蜂鳴器是**被動式**、GPIO 直推：程式用 PWM 響 2700／4000 Hz 警報聲（#86）。要再更大聲需 NPN 電晶體（S8050／2N2222，基極串 1 kΩ）改用 5 V 推 |
| PIR | GPIO17 | 有接、測試會動，**目前沒有程式使用** |
| USB 相機 | AIRHUG 02 | **編號會變**（曾是 video0，現在是 video1）→ 用固定路徑 `/dev/v4l/by-id/usb-_AIRHUG_02_20220331-video-index0` |

## 4. 服務與設定檔（Pi 上手寫的，不在 repo）

```
/etc/systemd/system/smartbin-node.service
  WorkingDirectory=/home/justin            ← lgpio 需要可寫目錄（#31）
  EnvironmentFile=/etc/smartbin/node.env   ← SMARTBIN_API、BIN_ID、DEVICE_TOKEN、HX711_OFFSET/SCALE（秘密，chmod 600）
  ExecStart=python3 ~/Justin/edge/pi-demo/node_pi.py --lcd-addr 0x3f --depth-cm 30 --interval 1 --fast
  User=justin

/etc/systemd/system/smartbin-gate-demo.service
  WorkingDirectory=/home/justin
  EnvironmentFile=/etc/smartbin/node.env
  Environment=GATE_CAMERA=/dev/v4l/by-id/usb-_AIRHUG_02_20220331-video-index0
  ExecStart=~/Justin/edge/vision-gate/run-gate.sh --open-angle 90 --close-angle 0
  User=justin

cloudflared.service（tunnel token 安裝，開機自動）
~/Justin/deploy/.env    ← ADMIN_TOKEN、PUBLIC_URL（秘密）
~/yolo11n.onnx          ← COCO 預訓練、imgsz 320（不進 repo）
/tmp/smartbin-gate-mode／-policy／smartbin-gate.json  ← 閘門模式、策略、LCD 用的擋板狀態（重開機會清掉）
```

- 注意：`--depth-cm 30` 是暫時值。**黑桶裝好後，要量感測器到桶底的實際距離**，並同步修改後端 NTNU-01 的 `depth_mm`（重新 `POST /api/bins` 會換 token，也要更新 node.env）。
- repo 裡的 `edge/pi-demo/smartbin-node.service`（#31）是 `smartbin` 帳號＋`/opt/smartbin` 的正式版；Demo 機用的版本已收進 `deploy/pi-demo/`（#63），用 `deploy/pi-demo/install-demo.sh --check` 比對、`install-demo.sh` 安裝（見 `deploy/DEMO.md` 第 5 步）。

## 5. 目前功能（main 上都已合併）

| 功能 | PR |
|---|---|
| node 開機服務、systemd 工作目錄修正 | #31 |
| history API＋調度台時間曲線（預設 10 分鐘，不亂跳） | #33、#52 |
| 系統流程圖頁 `/static/flow.html` | #35 |
| LCD 顯示擋板 `OPEN`／`REJECT` | #37 |
| 擋板到位停 PWM（`--servo-hold` 可關） | #38 |
| 調度台與地圖 RWD 改版 | #40 |
| 遠端控制：開關門、測試拒收、劇本／相機切換、LCD 文字、立即量測、歸零（`run-gate.sh`） | #42 |
| 相機模式限制 onnxruntime 2 執行緒＋nice，感測 `--fast` | #44 |
| 秤重 ±50 g 視為 0 | #47 |
| 重新整理按鈕／倒數；`/` 轉址保留參數 | #48 |
| 網站預設每秒更新、背景分頁暫停 | #50 |
| 元件狀態卡、遮擋原因、相機辨識示意圖 | #54 |
| 閘門 3 秒查桶況、被擋鎖定、策略（自動／強制開／強制鎖）、判斷原因 | #57 |
| 調度台按鈕開啟的低畫質即時照片（5 分鐘自動停、只存記憶體） | #58 |

## 6. 尚未解決／進行中

1. **相機模式拿杯子不開門**（實機回報）。可能原因依序是：
   - (a) 杯子離鏡頭太近，面積 > 投入口 35%，被判成「太大」而拒收
   - (b) 人入鏡被當成 `hand`，所以門不關
   - (c) 超音波被擋 → 閘門鎖住
   - (d) COCO 在 320 解析度下認不出手拿的杯子
   - (e) `slot_roi` 沒對準實際投入口

   **相機裝到板子上之後**，用調度台的「即時照片＋判斷原因」對照調整。
2. **`slot_roi`／`ground_roi` 寫死在 `Cfg`**（`(0.35,0.05,0.65,0.35)`／`(0,0.45,1,1)`），沒辦法從外部調整。
3. **PR #61（開啟中，RokuSennyou）**：新增 `--backend roi` 背景相減，不需要模型，是 12/8 決定的 L1 方案（#11）。**`run-gate.sh` 的相機模式目前寫死 onnx**，#61 合併後要決定相機模式用 roi 還是 onnx。不要改 #61 的分支；需要的話在 PR 留言。
4. **#60 擋板太重**（機構，需人工）。
5. **#30 遮擋策略**：#57 已做成 `GATE_LOCK_BLOCKED`（預設鎖定），等 Hugo 正式決定。
6. **#14 LINE 外溢／違規推播**、**#9 LINE bot**：還沒做。
7. PIR 未使用；蜂鳴器改用 PWM 警報聲後變大聲（#86），要再大聲需加電晶體（硬體）。
8. 實機待驗證的 PR：#42、#44、#47、#54、#57、#58（驗收條件裡有「實機待測」的項目）。

## 7. 建議的優化順序（給 Pi 上的 agent）

每一項都要**先確認或開 issue → 分支 → 測試 → PR → 等 @whyhugo review，不要自己合併**。標「需人工」的部分，寫清楚要人做哪些步驟。

1. **重新校正（需人工配合）**：黑桶放上秤台後跑 `--tare`／`--calibrate 600`；量實際桶深；更新 node.env 和後端 `depth_mm`。
2. **相機裝好後對準 ROI**：開即時照片拍一張，算出投入口和地面的正規化座標。
   → **程式**：把 `slot_roi`／`ground_roi`／`max_item_area` 改成可以用環境變數或遠端指令調整，調度台在照片上拖拉或輸入（開新 issue）。
3. **相機模式判斷穩定度**：
   - 用 20 次投入測試（#11 的表格）比較 onnx 和 roi（#61）的 FPS 和正確率
   - 依結果讓 `run-gate.sh` 支援選擇後端（例如 `GATE_CAMERA_BACKEND=roi|onnx`）
   - 必要時調整 `conf`、`confirm_frames`、`max_item_area`
4. **擋板實機**（#60 完成後）：用遠端「強制開啟／強制鎖定」確認開關角度，連續 20 次。
5. **服務收斂**：Pi 上手寫的服務檔和 repo 版本不一致（帳號、路徑、run-gate.sh、GATE_CAMERA）。可以考慮在 repo 提供 Demo 版服務檔和安裝腳本，讓重灌時能重現。
6. **穩定性**：`/tmp` 的模式和策略檔重開機會消失（目前是刻意的）、網路斷線時的 spool 補送、CPU 溫度與降頻監控（可以放進元件狀態）。
7. 之後：PIR（有人靠近才開相機或 LCD 背光，省 CPU）、#14 LINE 推播。

## 8. 常用檢查指令

```bash
systemctl is-active smartbin-node smartbin-gate-demo cloudflared
journalctl -u smartbin-node -f                      # 每秒「已上傳」、dist/weight
journalctl -u smartbin-gate-demo -f                 # GATE OPEN/CLOSE、REMOTE、實際 FPS
pgrep -af "node_pi|gate.py|run-gate"                # 不能有兩個 gate.py
top -b -n1 | head -15                               # 相機模式 gate.py 應 ≤200%、NI=10
curl -s https://bin.ntnu.cc/api/health
cd ~/Justin && python -m pytest tests -q            # 改程式後必跑
```

更新部署：
```bash
cd ~/Justin && git pull && sudo systemctl restart smartbin-node smartbin-gate-demo \
  && cd deploy && docker compose -f docker-compose.demo.yml up -d --build
```

> 停掉服務手動測硬體時，記得先 `sudo systemctl stop smartbin-gate-demo`（伺服、LED、相機同時只能有一支程式使用）；LCD 由 `smartbin-node` 佔用。
