// Chinese strings for the tools area. Keys are the exact English source text used with t().
export const zhTools: Record<string, string> = {
	// storage module side names (src/lib/side.ts)
	Front: '前侧',
	Back: '后侧',
	Left: '左侧',
	Right: '右侧',

	// label printer
	'Printer • Openshelf': '标签打印机 • Openshelf',
	'loading printer data...': '正在加载标签打印机数据...',
	'printer status': '标签打印机状态',
	connected: '已连接',
	healthy: '自检',
	paper: '纸张',
	cover: '盖板',
	simulated: '模拟',
	out: '缺纸',
	'near end': '纸量偏低',
	ok: '正常',
	'label settings': '标签设置',
	'feed dots': '走纸点数',
	'item labels': '物品标签',
	'QR module dots': 'QR 模块点数',
	'human-readable text': '人眼可读文字',
	'test label': '测试标签',
	code: '条码',
	'print as': '打印格式',
	'same as item labels': '与物品标签相同',
	'save settings': '保存设置',
	on: '开',
	off: '关',
	'Failed to read printer status.': '读取标签打印机状态失败。',
	'Failed to read printer config.': '读取标签打印机配置失败。',
	'Failed to save printer config.': '保存标签打印机配置失败。',
	'Feed dots must be a whole number from 0 to 128.': '走纸点数必须是 0 到 128 之间的整数。',
	'QR module dots must be a whole number from 2 to 8.': 'QR 模块点数必须是 2 到 8 之间的整数。',
	'Enter a code to print.': '输入要打印的条码。',
	'Printed {barcode} as {symbology}.': '已按 {symbology} 打印条码 {barcode}。',
	'Saved: feed {feed} dots, item labels {symbology}, QR module {qrDots} dots, text {text}.':
		'已保存：走纸 {feed} 点，物品标签 {symbology}，QR 模块 {qrDots} 点，文字 {text}。',

	// Wi-Fi
	'Wifi • Openshelf': 'Wi-Fi • Openshelf',
	connect: '连接',
	network: '网络',
	password: '密码',
	signal: '信号',
	'scanning...': '扫描中...',
	'no networks found': '未找到网络',
	'switching networks may briefly drop this connection; networks will refresh shortly.':
		'切换网络会短暂断开当前连接，网络列表稍后自动刷新。',
	'Failed to scan networks.': '网络扫描失败。',
	'Failed to connect.': '连接失败。',
	'Enter a network name.': '输入网络名称。',
	'Enter a password.': '输入密码。',

	// barcode scanner
	'Scanner • Openshelf': '扫码枪 • Openshelf',
	'loading scanner data...': '正在加载扫码枪数据...',
	'scanner status': '扫码枪状态',
	'latest reading': '最近读数',
	'simulated scan': '模拟扫码',
	'send scan': '发送扫码',
	'Scan sent.': '扫码已发送。',
	'Failed to read scanner status.': '读取扫码枪状态失败。',
	'Failed to send scan.': '发送扫码失败。',
	'Enter a code to send.': '输入要发送的条码。'
};
