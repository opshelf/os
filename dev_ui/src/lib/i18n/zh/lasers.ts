// Chinese strings for the lasers area. Keys are the exact English source text used with t().
export const zhLasers: Record<string, string> = {
	'Lasers • Openshelf': '激光 • Openshelf',
	lasers: '激光',
	'calibration laser': '校准激光',
	'tray laser': '托盘激光',
	'distance mm': '距离 mm',
	'last read ms': '上次读取 (ms)',
	'waiting for laser readings...': '正在等待激光读数...',
	'{name} is not configured on this machine. The machine config has no {config_path}.':
		'{name}未配置。机器配置中没有 {config_path}。',
	'The laser reading failed.': '激光读取失败。',
	'The laser stream sent a frame that is not JSON.': '激光读取流返回的帧不是 JSON。',
	'Lost connection to the laser stream. Reconnecting.': '激光读取流连接中断，正在自动重连。'
};
