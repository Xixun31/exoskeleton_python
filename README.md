# exoskeleton_python

專案內容為與 STM32 與藍牙感測器進行通訊的 Python 腳本，包含 IMU、壓力感測、藍牙連線與 UART 讀寫相關功能。現已依感測器與功能進行模組化分類。

## 專案結構

```
exoskeleton_python/
├── encoder/ imu/ foot_sensor/ flex_sensor/ bluetooth/ esp32_bluetooth/ ...   # 程式（依感測器分類）
├── data/<感測器>/      # 原始量測與訓練資料（foot_data.xlsx、new_data.xlsx、run021*.csv、flex 紀錄…）
├── results/<感測器>/   # 程式產生的報告、圖、模型（imu/run1~19、regression_output_*、validation_output…）
├── docs/               # 工作紀錄
└── requirements.txt
```

- 腳本用 `__file__` 找路徑：讀 `data/<感測器>/`、寫到 `results/<感測器>/`，**在哪個資料夾執行都可以**。
- 足底驗證 / 殘差分析使用的模型：`results/foot_sensor/regression_output_linear_training/三種校正方式1030_142455/`（`MODEL_DIR`）。
- IMU 頻率響應：`imu_encoder_freq_response.py` 輸出到 `results/imu/`，整理成 `results/imu/runN/` 後用 `compare_runs.py runN runM` 比較。

### 📂 [encoder/](encoder/) - 編碼器測試與分析工具
- [encoder.py](encoder/encoder.py)：即時編碼器角度讀取與 Matplotlib 動態波形繪圖程式。
- [encoder_calibration_helper.py](encoder/encoder_calibration_helper.py)：互動式編碼器靜態角度多點校正與分析工具，支援**自動方向反轉判定**與**自訂零點校正基準**，可輸出報告與誤差分布圖。
- [record_dynamic_encoder.py](encoder/record_dynamic_encoder.py)：連續記錄編碼器動態旋轉（如 90 度/180 度）動作的工具，自動分割旋轉區間、估算角速度並計算動態範圍誤差。
- [generate_chart_from_data.py](encoder/generate_chart_from_data.py)：由特定量測數據重新計算並繪製校正誤差曲線的輔助腳本。

### 📂 [imu/](imu/) - 慣性感測器測試與分析工具
- [imu.py](imu/imu.py)：單一 IMU 感測器資料讀取與解析。
- [imu_spi.py](imu/imu_spi.py)、[imu2spi.py](imu/imu2spi.py)、[imu_spi_hex2float.py](imu/imu_spi_hex2float.py)：IMU SPI 介面通訊測試與 hex→float 轉換。
- [stm32_imu_uart.py](imu/stm32_imu_uart.py)：自 STM32 讀取單一 IMU 的 UART 資料並進行即時繪圖。
- [stm32_dual_imu_table.py](imu/stm32_dual_imu_table.py)：讀取雙 UART IMU 並在終端機輸出即時表格，同時將數據記錄到 `imu_data.csv`。
- [stm32_dual_imu_chart.py](imu/stm32_dual_imu_chart.py)：即時顯示雙 IMU 的歐拉角、加速度與角速度對比曲線。
- [analyze_static_error.py](imu/analyze_static_error.py)：統計分析靜態 IMU 數據，生成 Bias、噪聲標準差與 P-P 波動報告。
- [pitch_calibration_helper.py](imu/pitch_calibration_helper.py)：互動式 Pitch 靜態角度多點校正工具，自動扣除安裝偏置，生成校正 CSV 並繪製誤差分布圖。
- [record_dynamic_pitch.py](imu/record_dynamic_pitch.py)：連續記錄來回擺動時的 Pitch 數據，並繪製兩顆 IMU 動態角度與同步差值曲線。
- [render_captured_data.py](imu/render_captured_data.py)：用以從中斷緩衝區中手動重建校正報告與繪圖的備用工具。
- [live_plot_enc_imu.py](imu/live_plot_enc_imu.py)：搭配 exoskeleton_mbed 的 `final/enc_imu_sd_logger`，即時顯示兩顆 encoder 角度與 IMU 姿態角、角速度、加速度，確認感測器是否正常。

### 📂 [bluetooth/](bluetooth/) - 藍牙與 BLE 通訊工具
- [bluetooth_manager.py](bluetooth/bluetooth_manager.py)：藍牙裝置掃描與連線管理。
- [findbluetooth.py](bluetooth/findbluetooth.py)：搜尋附近的藍牙設備。
- [readble.py](bluetooth/readble.py)：自藍牙/BLE 裝置讀取感測器資料。
- [writetoble.py](bluetooth/writetoble.py)：向藍牙/BLE 裝置發送寫入控制指令。

### 📂 [utils/](utils/) - 通用與輔用工具
- [genppt.py](utils/genppt.py)、[html2pptx.py](utils/html2pptx.py)：簡報自動生成與 HTML 轉換工具。
- [encoder_imu.html](utils/encoder_imu.html)：編碼器與 IMU 動態展示網頁。
- [baud.py](utils/baud.py)：串口通訊鮑率設定與計算輔助工具。
- [read_stm32.py](utils/read_stm32.py)：從 STM32 裝置讀取 UART 資料。

### 📂 [foot_sensor/](foot_sensor/) - 足底壓力感測器
- [foot_sensor_ble.py](foot_sensor/foot_sensor_ble.py)（原 `FootSensor.py`）、[realtime_foot_sensor.py](foot_sensor/realtime_foot_sensor.py)、[realtime_heatmap.py](foot_sensor/realtime_heatmap.py)、[foot_pressure_gui_v1.py](foot_sensor/foot_pressure_gui_v1.py)：即時讀取與顯示。
- [features.py](foot_sensor/features.py)：訓練與驗證共用的特徵萃取模組。
- [regression_condition_linear.py](foot_sensor/regression_condition_linear.py)、[bw_linear_18pt_joint.py](foot_sensor/bw_linear_18pt_joint.py)、[single_leg_linear_calibration.py](foot_sensor/single_leg_linear_calibration.py)：校正模型訓練。
- [validate_new_subject.py](foot_sensor/validate_new_subject.py)、[verify.py](foot_sensor/verify.py)（原 `vertify.py`）、[residual_analysis.py](foot_sensor/residual_analysis.py)、[compare_*.py](foot_sensor/)：驗證與比較。
- [sensor_regression_record.py](foot_sensor/sensor_regression_record.py)（原 `sonsor_regression_record.py`）：收集訓練資料。

### 📂 其他目錄
- [foot_sensor_testing/](foot_sensor_testing/)：足底感測器 BLE 位址 / notify 測試。
- [esp32_bluetooth/](esp32_bluetooth/)（原 `Esp32_bluetooth`）：ESP32 藍牙壓力測試與插值。
- [hm10_test/](hm10_test/)、[usb_receiver_test/](usb_receiver_test/)：HM-10 與 USB 接收端壓力測試。
- [flex_sensor/](flex_sensor/)：軟性彎曲感測器資料讀取與解析。
- `regression_output_*`、`model_comparison_output/`、`weight_calibration_comparison/`：模型訓練產出。

## 安裝與執行

1. 建議使用虛擬環境：
   ```bash
   python3 -m venv venv
   source venv/bin/activate
   ```
2. 安裝依賴套件（若有需要）：
   ```bash
   pip install -r requirements.txt
   ```
3. 進入對應資料夾執行腳本，例如執行編碼器動態測試：
   ```bash
   cd encoder
   python3 record_dynamic_encoder.py
   ```

## 注意事項

- 執行任何通訊腳本前，請確認硬體裝置（如 STM32、USB 串口、藍牙）已正確連接並正常運作。
- 大部分測試工具在執行結束後（如按下 `Ctrl+C` 或 `q` 退出時）均會自動在該腳本所在目錄生成對應的 `.csv` 數據報告與 `.png` 分析曲線圖。
