STYLE = """
QWidget {
    color:#182e3b;
    font:13px "Microsoft YaHei UI";
}
QMainWindow, QWidget#workspace, QScrollArea { background:#edf1f4; border:0; }
QFrame#panel { background:#ffffff; border:1px solid #dae1e6; border-radius:14px; }
QFrame#player { background:#142d3c; border-radius:14px; }
QLabel#brand { font:700 23px "Segoe UI"; letter-spacing:1px; }
QLabel#heading { font-size:16px; font-weight:700; }
QLabel#secondary, QLabel#status { color:#5a717e; font-size:12px; }
QLabel#number { font:600 14px "Segoe UI"; color:#057b77; }
QLabel#freq { font:600 12px "Segoe UI"; color:#546d7f; }
QLabel#track { color:#f1f8fa; font-weight:600; font-size:14px; }
QLabel#time { color:#bdd3db; font:13px "Consolas"; }
QLabel#connected { color:#057671; font-weight:600; }
QPushButton, QComboBox, QSpinBox {
    background:#f6f8fa; border:1px solid #d8e1e6; border-radius:7px;
    padding:0px 10px; min-height:30px;
}
QComboBox { padding-right:18px; }
QSpinBox { padding:0px 2px; min-height:27px; font:14px "Segoe UI"; }
QComboBox QAbstractItemView { background:white; selection-background-color:#10837c; }
QPushButton:hover, QComboBox:hover, QSpinBox:hover { background:#e8f1f4; border-color:#a1c2c9; }
QPushButton:pressed { background:#d7e6ed; }
QPushButton:checked { background:#e2f6f2; color:#006c63; border-color:#85ccc2; font-weight:600; }
QPushButton#mute:checked, QPushButton#bypass:checked {
    background:#fff2dd; color:#935000; border-color:#e7c490;
}
QPushButton#connect { background:#087f77; color:white; border-color:#087f77; font-weight:600; }
QPushButton#connect:hover { background:#00675f; }
QPushButton#tab { font-weight:600; font-size:14px; padding:0px 13px; }
QPushButton#tab:checked { background:#173746; border-color:#173746; color:white; }
QPushButton#record { background:#b93547; color:white; border-color:#b93547; font-weight:600; }
QPushButton#record:hover { background:#a12839; }
QPushButton#record:disabled { background:#edf1f4; border-color:#e3e9ed; color:#728591; }
QPushButton#process:checked:disabled { color:#117164; }
QPushButton#disconnect { background:white; color:#314c59; }
QPushButton#play { min-height:46px; background:#57e0c3; border:0; border-radius:23px; padding:0; }
QPushButton#play:hover { background:#89f0d8; }
QPushButton#play:disabled { background:#54757e; }
QPushButton#stop, QPushButton#browse {
    background:#233e4e; color:white; border:1px solid #47616d;
}
QPushButton#stop { padding:0; border-radius:18px; }
QPushButton#stop:hover, QPushButton#browse:hover { background:#345469; }
QPushButton:disabled { color:#90a1ad; }
QPushButton:focus, QComboBox:focus, QSpinBox:focus { border-color:#2f9893; }
QSlider::groove:horizontal { height:6px; background:#e2e9ed; border-radius:3px; }
QSlider::sub-page:horizontal { background:#138e85; border-radius:3px; }
QSlider::handle:horizontal { background:#ffffff; width:12px; border:3px solid #0c897f; border-radius:9px; margin:-6px 0; }
QSlider#seek::groove:horizontal { height:5px; background:#49616d; }
QSlider#seek::sub-page:horizontal { background:#55dcc2; }
QSlider#seek::handle:horizontal { background:#55dcc2; border:none; width:13px; border-radius:6px; margin:-4px 0; }
QSlider::groove:vertical { width:5px; background:#e0e8ec; border-radius:2px; }
QSlider::add-page:vertical { background:#78cfc2; border-radius:2px; }
QSlider::handle:vertical { height:13px; margin:0 -7px; background:#0b847c; border-radius:5px; }
QSlider::handle:vertical:hover, QSlider::handle:vertical:focus { background:#005f58; }
QToolTip { color:white; background:#183441; padding:5px; border:0; }
"""
