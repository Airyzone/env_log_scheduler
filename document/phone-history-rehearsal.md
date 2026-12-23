# 2024-08-17 歷史回補隔離重演契約

本工具只支援隔離資料庫 `rehearsal_only`（127.0.0.1、MongoDB 4.4.29、單節點 replica set rs0test）；正式 AZ02 永遠不透過此 CLI 執行。原始 BSON、舊摘要 BSON 及批次計畫含私人資料，放在有 0700 權限的專用臨時目錄、每檔 0600，不進 Git、不分享。原始備份和已發布常態隊列不修改。

1. 經 AZ02 現有 SSH 別名唯讀核對 azureuser@az02，再取得已驗證的 8/17 原始 BSON 與 verified.json，和同日現存 phone_log_10min 原始 BSON 快照。先、後均確認當日 raw=0，舊摘要數 230,552。原始 SHA256 由 verified.json 對照。若不符不繼續。
2. 在 Mac 用已存在的 mongo:4.4.29 image，另起唯一命名、loopback port 的 2 GiB Docker 容器，啟用 rs0test；不使用正式 URI 或正式 .env。把原始 BSON 按原順序插入 raw_backup、舊摘要插入 phone_log_10min、phone_log 保持空；建立日期和 UUID/日期索引。初始化隔離 registry（不可在正式環境做此示範）。
3. 使用 `.venv/bin/python rehearse_phone_history_reprocess.py <loopback URI> <private plan directory> --raw <raw.bson> --source-manifest <verified.json> --old <old.bson>`。驗證來源逐筆所有權、逐時筆數、原始備份 hash，新舊共享 ID 連通分組及每個批次實際 BSON byte 上限。任何缺失/重複來源、超上限、雜湊錯誤即停止。
4. 使用同一工具 `--direction new --operation-id <unique rehearsal id>` 執行新摘要；重跑同計畫及 ID 會依完整內容辨認已完成批次。可用函式 execute(..., interrupt_after=21, simulate=True) 演練中斷/顯式 abort/模擬回覆遺失。反向使用 `--direction old --operation-id <different unique rehearsal id>`。操作 ID 綁定方向和 plan.json SHA；manifest tamper、競爭 owner 禁止。active fence 持續到最後實際內容完整核對。讀方日期 fence 必須獨立驗收。
5. 2026-12-23 完整數據：260,557 原始 → 230,552 舊摘要 → 9,381 新摘要，來源/逐時筆數精確，距離 99.72649%；6,496 components、68 transactions、最大 4,460 舊份/2,077,678 bytes。21 批後停止再接 47、反向 68、全量內容還原及兩向 no-op 通過。完整規劃測試 RSS 約 752 MiB，**不可推論 AZ02 資源安全**。51 個相關 pytest + Pyright 0；另以小量實際 Mongo 驗證 plan hash 與目標身分保護。

正式尚未放行：確認所有 API 讀者的精確日期 guard、兩槽和 ENVSYS 同契約、晚到歷史來源的 writer 競爭／無資料遺失、同日 scheduler/maintenance 排他、獨立 writer RAM 與 data/root disk 上限、完全復原及備份原子耐久性。正式方案另送核准。既有每日 03:00 queue 不修改。

## 2026-12-23 17:50：晚到資料／常態排程排他驗收

以伺服器生成命名空間 `late-phone-v1:<32位hex>` 保存保留日的實際 `PhoneLog.add` 新來源，不從客戶端采信 ID；保留原 ingestion 去重規則，不在感測 insert 完成後以 409 擋 phone_log 寫入。兩槽、scheduler 與 queue 準備必須使用完全相同的 `PHONE_LOG_HISTORY_RESERVED_DATES=2024-08-17`；該保留必須在讀鎖關閉後仍生效。預設空設定的其他日期不改變。一般壓縮及 queue 選日略過保留日，指定保留日執行拒絕；`PhoneLog.fill_database` 也禁止跨入保留日期的刪除/重建。同日原始資料不能因新到而讓隔日常態隊列卡住。

隔離執行的 `allow_late=True` 先驗證兩側密封來源 ID 均不使用新命名空間；全程只替換既有 compact，晚到 raw 不刪。非命名空間的 raw（包含舊來源 ID 再次出現）拒絕並保持既有 active fence，不能自行判定有效或刪除。正式操作前必須確認舊 worker 全數退場、其他維護寫者已排除，否則關閉前的最後一次 raw 查核與異常寫入仍有競爭。此協議只保證受控 app/scheduler 入口，不假定任意管理者直接插入亦安全。

實際隔離 Mongo4.4.29 合成測試以 ENV 原本 PhoneLog.add、get_day_hourly_stats、get_heatmap、get_location、guard（僅替換 global repository 初始化）及 scheduler 選日重演：前/進行中/最後查核關閉間/關閉後各一筆新來源全部保留且不漏算；active 日期讀取拒絕、競爭 owner 拒絕、原始 ID 再出現拒絕且不刪、恢復/反轉後新來源均可讀、普通隊列改選次日。42 ENV tests、54 scheduler tests、相關 Pyright 0；另複驗實際寫入/三讀取入口。正式原始資料唯讀取得、隔離全量再次重演：260,557 原始→230,552 舊→9,381 新，距離 99.7264913%；68批、21中斷續47、反轉68均驗證內容；4筆合成晚到 raw 跨所有階段完整保留。規劃 9.29s、RSS 789,348,352 B；獨立替換程序前進25.03s、RSS 78,643,200 B（75MiB）、反轉19.74s、峰值 84,164,608 B（80.27MiB），最大單批0.385s。Mac 與 AZ02 容量不可直接等同，資料及 plan 暫存均清理。無正式部署或資料改動。

下一步：做 active 部分替換的直接反轉（不可強制先完成前進），以精確 plan SHA / 原 owner / revision 的 CAS 轉交；舊 writer 的每筆 txn 必須對 fence 文件做實際條件寫入以在轉交時建立 write conflict（讀取 snapshot 本身不足），檢查正常/abort/未知 commit/兩 writer 突遇轉交；非命名空間晚到時可安全還原 compact 但不開讀鎖直到完成來源對帳。確定正式部署兩槽、scheduler、queue helper 同 scope 並禁止 unguarded fallback；AZ02 正式寫者/磁碟上限、唯一私有耐久 plan 原子發布、權限、檔案雜湊與回復步驟驗證。仍須另行核准正式操作。03:00 混合隊列不變。

## 2026-12-23 18:27：直接中途反轉及正式前置條件

- Active forward 綁精確 plan SHA、方向、owner/revision。明確 CAS 轉交至同一 plan 的新 rollback owner（revision+1、active 保持），永久記錄 retired 前向 owner，拒絕日後重新開啟。每批 transaction 對同一 registry 文檔持有實際條件遞增 batch_serial 寫入，防止只有 snapshot read 時過期 transaction 在轉交後提交；serial 不改供讀方使用的 revision。轉交後重新分類每批內容；未知 commit 先辨認真實 sealed 狀態，不盲重播。
- 實際 Mongo 4.4.29 合成驗證：兩批 forward 到一半，直接回退、回退再中斷續跑；原 ID 再出現則 compact 可如實復原但仍持續 active、保留不明 raw，讀方 409，只有來源對帳才能開鎖；故障模擬在真正 commit 後丟 AutoReconnect，直接 rollback 成功；舊 snapshot 在轉交後實際條件寫入失敗；先持有 registry 寫入時轉交等待到 transaction 完成，再拒絕舊 owner；資源不足中斷保留 fence。56 scheduler tests，43 ENV tests，新增 release preflight test 1，相關 Pyright 0。
- 完整真實資料再一次唯讀取得隔離 8/17：新 plan 原子發布 68批/111,858,108 BSON bytes，規劃9.39s/787,513,344 B；只前進21批（11.16s、73,154,560 B、現存摘要158,078），不完成剩餘47批即直接反轉；反轉7批再次中斷再反轉14批、24.30s、峰值82,853,888 B（79.02MiB）、最大批0.184s，舊230,552筆完整對帳，4筆合成晚到 raw 完整保留，過期 forward owner 拒絕，無正式更動。全量原始/摘要/plan 暫存與隔離容器清理。
- `publish_sealed_plan` 以私有 staging + fsync 檔案與目錄 + 同一 FS rename + parent fsync 發布，清冊≤512KiB、批次≤4096、單批≤2MiB、全部≤256MiB。已有目的地拒絕覆寫，失敗 staging 不當成已發布 plan。CLI 建計畫時必須傳私有已存在父資料夾下「尚不存在」的目錄名。資料轉移正式前須獨立完整驗 hash，保留原始 raw、舊摘要及 plan 歸檔。
- 18:19 AZ02 唯讀：root/backup free 9,219,653,632 B，data free 11,962,114,048 B，MemAvailable 919,880 KiB（約898 MiB），當時滿足建議 writer gate（root/data ≥ max(6GiB,20%)+1GiB、mem_available≥512MiB、writer RSS≤192MiB）。此是單次快照，正式開始/每批/結束仍需重驗，Linux 探測 helper 及預算拒絕測試已寫、尚未部署/未在正式執行。規劃峰值~750MiB 必須在 Mac 建、writer 獨立程序執行。
- 正式兩槽 compact read 已開，但尚無新 guard/保留日期/scheduler module。新增 ENV startup 確保 reserved dates 明確一致的 guard+compact+scope；新增 `phone_history_release_preflight.py` 核對四角色 guard 檔案/ENV 設定/ENVSYS 四入口雜湊（不輸出 .env 值，結果僅 disk config 文件，不等同 live）；`manage_env.sh` 若永久清冊已發布則切槽前及回退檢查兩槽同 scope 等，無清冊有非空 reserve 則拒絕。今後 A/B 允許分別經驗收相容版本並更新 per-slot hash。不可以直接以舊腳本繞過，須核對實際執行腳本。
- ENVSYS Flutter 3.50.0 6 tests pass、7個改動檔 analyze 無 error/warning（8 既有資訊級 lint），JS release 建置成功；既有 wasm dry run 不相容警告，不是 JS build 失敗。完整候選存本機 `Flutter/env_sys/build/phone_history_candidate_20261223_1825/web`，Web cache 1.1.48+168-20261223102510，既有 build/web 不覆蓋。release `expected.json` 兄弟檔 SHA fa46ad3ecd30f5b8ec55c0ec32876fcf1b3781ff42665758f6350cda8981ced9，同一組本機代碼雜湊、合成鏡像正式 scope 預檢通過。
- **正式需要另行同意的分段步驟**：A/B 先保留現有後端和 web 回復副本，在無 active fence 且 flags 關閉時將同一 guard 版本更新兩槽及 scheduler/queue helper/實際切換腳本；獨立 ENVSYS 發布上述版本、驗證 public fingerprint 與資產；初始化唯一永久 registry（days={}，嚴禁覆寫）與完整私有 release manifest（驗 hash），再設兩 API 槽及 scheduler 的 exact 8/17 reserve/guard flags。候選 inactive slot 先重啟驗證，檔案/配置 gate 通過才切流量，停止原槽舊 worker、以新設定重啟，排空前不開維護 fence。驗證兩槽的實際進程/啟動與設定、單一 scheduler 按原03:00 queue、正式 web，必要時只以明確授權的合成 409/不改 compact 的 fence-read 測試驗收；可切回仍受保護的舊槽，不允許回到 unguarded code/清冊，出錯停止。正式 writer 尚僅有隔離 CLI，另需針對 az02 唯一 host/使用者/DB/primary/manifest/日範圍與資源限額的可核准獨立入口，禁止直接放寬隔離工具；完成前絕不真正回補。03:00 8/28 隊列維持，目前不改任何正式設定。
