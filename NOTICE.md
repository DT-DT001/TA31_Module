# AC101B Module · 许可与源文件

**SPDX-License-Identifier: CERN-OHL-S-2.0**

硬件设计署名为 DarkThunder。项目由 [DT-DT001](https://github.com/DT-DT001) 发布。

本项目原创的硬件设计、生产资料、ESP32-P4 固件源码、Windows 上位机源码、测试工具与配套文档按 [CERN Open Hardware Licence Version 2 – Strongly Reciprocal](LICENSES/CERN-OHL-S-2.0.txt) 发布。许可原文和免责声明见该文件，根目录的 LICENSE 保留相同文本。

## 源文件位置 / Source Location

- 项目主页为 <https://github.com/DT-DT001/AC101B_Module>。
- V1.0.0 对应的硬件工程、制造资料、程序源码和构建步骤见 <https://github.com/DT-DT001/AC101B_Module/tree/V1.0.0>。
- V1.0.0 发布日期为 2026-12-14，首次公开 AC101B 双麦音频模块及配套的 ESP32-P4 测试固件、Windows 控制台和测试工具。

## 第三方组件

EDA 库中的符号、封装、模型和其他第三方资料保留原有标识及适用许可。ESP-IDF、Python、Qt、PySide6、NumPy、pySerial、PyInstaller 及其他第三方库和运行环境的许可归各自权利人所有。上述项目许可仅适用于本项目的原创部分。

固件使用 [ESP-IDF v6.1](https://github.com/espressif/esp-idf/tree/v6.1) 及其组件，参见 [ESP-IDF 许可及组件声明](https://github.com/espressif/esp-idf/blob/v6.1/LICENSE) 和各组件随附文件。上位机依赖的版本见 host/requirements.txt，Windows 发布包附有第三方许可资料。
