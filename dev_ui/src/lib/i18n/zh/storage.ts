// Chinese strings for the storage area. Keys are the exact English source text used with t().
export const zhStorage: Record<string, string> = {
	// Editor sentinels and field names (x/y/z stay ASCII in every language).
	Mixed: '混合',
	mixed: '混合',
	width: '宽度',
	height: '高度',
	length: '长度',
	available: '可用',
	maintenance: '维护中',

	// Toolbar, grid and overlay copy.
	'add shelf': '添加货架',
	'add cell': '添加仓位',
	'edit': '编辑',
	'deselect': '取消选择',
	'delete': '删除',
	'delete shelf': '删除货架',
	'delete cell': '删除仓位',
	'delete cells': '删除仓位',
	'reset': '复位',
	'save': '保存',
	'loading storage grid...': '正在加载存储布局…',
	'no shelves on the {side} side': '{side} 侧没有货架',
	'{count} cell selected': '已选择 {count} 个仓位',
	'{count} cells selected': '已选择 {count} 个仓位',
	'move to cell': '移动到仓位',
	'testing': '测试',
	quick: '快速测试',
	cycle: '循环测试',
	store: '存入',
	retrieve: '取出',
	'abort test': '中止测试',
	'lock calibration': '锁定校准',
	'multi-item bin': '多件料箱',
	'bin barcode': '料箱条码',
	'Bin Type': '料箱类型',
	Regular: '单件料箱',
	Empty: '空仓位',
	random: '随机',
	'print label': '打印标签',
	rows: '行数',
	columns: '列数',
	'Storage • Openshelf': '存储 • Openshelf',
	'Calibration tab not found.': '找不到校准标签页。',

	// Validation and inline error copy.
	'{field} must be a number': '{field} 必须为数字',
	'{field} must be greater than zero': '{field} 必须大于 0',
	'Enter X, Y and Z to give this cell a calibration point.': '输入 X、Y、Z 以设置该仓位的校准点。',
	'Failed to load storage grid.': '存储布局加载失败。',
	'Failed to add shelf.': '添加货架失败。',
	'Failed to add cell.': '添加仓位失败。',
	'Failed to save cells.': '仓位保存失败。',
	'Failed to delete.': '删除失败。',
	'Failed to delete shelf.': '删除货架失败。',
	'Failed to delete cells.': '仓位删除失败。',

	// Confirmations.
	'Are you sure you want to delete the {count} selected cell?': '确定删除选中的 {count} 个仓位？',
	'Are you sure you want to delete the {count} selected cells?': '确定删除选中的 {count} 个仓位？',
	'Are you sure you want to delete {shelfCount} shelves and {cellCount} cells?':
		'确定删除 {shelfCount} 个货架和 {cellCount} 个仓位？',
	'Are you sure you want to delete {shelfCount} shelf and {cellCount} cell?':
		'确定删除 {shelfCount} 个货架和 {cellCount} 个仓位？',
	'Are you sure you want to delete {shelfCount} shelf and {cellCount} cells?':
		'确定删除 {shelfCount} 个货架和 {cellCount} 个仓位？',
	'Are you sure you want to delete {shelfCount} shelves and {cellCount} cell?':
		'确定删除 {shelfCount} 个货架和 {cellCount} 个仓位？',
	'Are you sure you want to delete {shelfCount} shelf?': '确定删除 {shelfCount} 个货架？',
	'Are you sure you want to delete {shelfCount} shelves?': '确定删除 {shelfCount} 个货架？',
	'Are you sure you want to delete {cellCount} cell?': '确定删除 {cellCount} 个仓位？',
	'Are you sure you want to delete {cellCount} cells?': '确定删除 {cellCount} 个仓位？',
	'Are you sure you want to delete shelf {shelf}?': '确定删除货架 {shelf}？',

	// Bin label printing.
	'Save the bin before printing; this cell has no saved multi-item bin.':
		'打印前先保存料箱；该仓位没有已保存的多件料箱。',
	'Save the bin before printing; the saved barcode for this cell is {barcode}.':
		'打印前先保存料箱；该仓位已保存的条码为 {barcode}。',
	'The printer is turned off, so the label was not printed.': '标签打印机电源已关闭，标签未打印。',
	'Printed {barcode}.': '已打印 {barcode}。',
	'Failed to print label.': '标签打印失败。',

	// Cell testing and its queue.
	'Timed out waiting for the command result.': '等待命令结果超时。',
	'Failed to start test queue.': '测试队列启动失败。',
	'Failed to abort test queue.': '测试队列中止失败。',
	'The test queue stopped because the API restarted.': 'API 重启，测试队列已停止。',
	'Failed at {label}.': '在 {label} 失败。',
	'Failed at {label}: {reason}.': '在 {label} 失败：{reason}。',
	'Test aborted.': '测试已中止。',
	'All tests passed.': '全部测试通过。'
};
