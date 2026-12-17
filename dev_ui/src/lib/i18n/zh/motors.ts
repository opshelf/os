// Chinese strings for the motors area. Keys are the exact English source text used with t().
export const zhMotors: Record<string, string> = {
	'Motors • Openshelf': '电机 • Openshelf',
	'loading motors...': '正在加载电机...',

	// section names interpolated into the {section} templates below (io renders as ASCII "IO")
	gantry: '龙门',
	tool: '工具',
	fridge: '冷藏',

	// buttons, table headers and badges
	'TEST ALL': '全部测试',
	'HOME ALL': '全部回零',
	'gantry motors': '龙门电机',
	'tool motors': '工具电机',
	'io motors': 'IO 电机',
	'FRIDGE MOTORS': '冷藏电机',
	MOVE: '移动',
	RECOVER: '恢复',
	id: '编号',
	motor: '电机',
	min: '下限',
	POSITION: '位置',
	'move to': '移动到',
	actions: '操作',
	TEST: '测试',
	OK: '通过',
	ERR: '错误',
	home: '回零',
	crash: '碰撞',
	'clear alarm': '清除报警',
	go: '执行',
	grip: '夹紧',
	release: '松开',
	open: '打开',
	close: '关闭',

	// load and poll failures
	'Failed to load motors.': '电机列表加载失败。',
	'The motor positions could not be read.': '无法读取电机位置。',

	// min limit switch checks
	'The {motor} min limit switch could not be read.': '无法读取{motor}的下限限位开关。',
	'The {motor} min limit switch reads {state} after homing, expected {expected}.':
		'回零后{motor}下限限位开关读数为{state}，预期{expected}。',
	'The {motor} min limit switch reads {state} away from home, expected {expected}.':
		'不在原点时{motor}下限限位开关读数为{state}，预期{expected}。',

	// crash / alarm / home per motor
	'Crash simulated for {motor}.': '已模拟{motor}碰撞。',
	'Failed to simulate crash for {motor}.': '模拟{motor}碰撞失败。',
	'Crash failed for {motor}.': '{motor}碰撞模拟失败。',
	'Alarm cleared for {motor}.': '已清除{motor}报警。',
	'Failed to clear alarm for {motor}.': '清除{motor}报警失败。',
	'Clear alarm failed for {motor}.': '{motor}清除报警失败。',
	'Homed {motor}.': '{motor}已回零。',
	'Failed to home {motor}.': '{motor}回零失败。',
	'Home failed for {motor}.': '{motor}回零失败。',

	// gripper and door
	'Gripper {state}.': '夹爪{state}。',
	'Gripper {state} failed.': '夹爪{state}失败。',
	'Door {action} complete.': '门{action}完成。',
	'Door {action} failed.': '门{action}失败。',

	// tests
	'The {motor} test failed.': '{motor}测试失败。',
	'The gripper test failed.': '夹爪测试失败。',
	'The {motor} test is complete.': '{motor}测试完成。',
	'Gripper test complete.': '夹爪测试完成。',
	'Test complete.': '测试完成。',

	// commands and section actions
	'Home command sent.': '已发送回零指令。',
	'Home command failed.': '回零指令发送失败。',
	'Homed the {section} motors.': '{section}电机已全部回零。',
	'Homing the {section} motors failed.': '{section}电机回零失败。',
	'Recover command sent.': '已发送恢复指令。',
	'Recover command failed.': '恢复指令发送失败。',

	// moves
	'Enter a position for {motor}.': '请输入{motor}的目标位置。',
	'Invalid position value for {motor}.': '{motor}位置数值无效。',
	'The {motor} position is unknown. Wait for the position readout.':
		'{motor}位置未知，等待位置读数。',
	'Failed to move {motor}.': '{motor}移动失败。',
	'Move failed for {motor}.': '{motor}移动失败。',
	'Moved {motor} to {position} {unit}.': '{motor}已移动到 {position} {unit}。',
	'Moved the {section} motors.': '已移动{section}电机。',
	'Moving the {section} motors failed.': '{section}电机移动失败。',

	// y axis tool clearance confirmation
	'tool not retracted': '工具未缩回',
	'move y anyway': '仍然移动 Y 轴',
	'home y anyway': '仍然回零 Y 轴',
	'Cancelled. The y axis did not move.': '已取消，Y 轴未移动。',

	// crashed robot: confirm a deliberate jog or door move
	'The robot is crashed. Move {target} only to free it.': '机器人已因故障停止。仅在需要解困时移动{target}。',
	'move anyway': '仍然移动',
	'Cancelled. The motor did not move.': '已取消，电机未移动。',
	'TEST ALL stopped because the {motor} test failed.': '{motor}测试失败，全部测试已停止。',

	// laser connection repair
	'If the laser did not start, repair its connection. The robot does not move.': '如果激光未启动，请修复其连接。机器人不会移动。',
	'REPAIR LASER CONNECTION': '修复激光连接',
	'The laser connection is working.': '激光连接正常。',
	'The laser repair failed.': '激光修复失败。',
	'Laser setting saved. Turn the robot off for 10 seconds, then back on to finish.': '激光设置已保存。关闭机器人电源 10 秒，然后重新打开以完成。',
	'repair the laser connection': '修复激光连接',
};
