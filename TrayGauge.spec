from PyInstaller.utils.hooks import collect_data_files

analysis = Analysis(
    ['traygauge.py'],
    datas=collect_data_files('webview', includes=['js/**', 'lib/**']),
    hiddenimports=['pystray._win32', 'webview.platforms.winforms',
                   'webview.platforms.edgechromium', 'clr'],
)
program = PYZ(analysis.pure)
launcher = EXE(
    program, analysis.scripts, [], exclude_binaries=True,
    name='TrayGauge', console=False, icon='assets/traygauge.ico',
)
auth_helper = EXE(
    program, analysis.scripts, [], exclude_binaries=True,
    name='TrayGaugeAuth', console=True, icon='assets/traygauge.ico',
)
app = COLLECT(
    launcher, auth_helper, analysis.binaries, analysis.datas,
    name='TrayGauge', upx=False,
)
