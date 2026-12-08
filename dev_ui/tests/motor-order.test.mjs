// Y-axis tool clearance and TEST ALL order: node tests/motor-order.test.mjs
import {
	extendedToolAxes,
	motorHomePath,
	motorMoveBody,
	runMotorTests
} from '../src/lib/motor-order.ts';

const out = [];
const check = (label, ok) => out.push(`${ok ? 'PASS' : 'FAIL'} ${label}`);
const json = JSON.stringify;
const configured = ['z_axis', 'stage', 'rotate'];

check(
	'an extended stage and an unhomed Z both need confirmation before Y moves',
	json(extendedToolAxes(configured, { z_axis: 0, stage: 40 }, ['z_axis'])) === json(['z_axis', 'stage'])
);
check(
	'a tool axis without a position reading needs confirmation',
	json(extendedToolAxes(configured, { z_axis: 0 }, [])) === json(['stage'])
);

const tested = [];
const stopped = await runMotorTests(['y_axis', 'x_axis', 'stage', 'z_axis', 'door'], async (name) => {
	tested.push(name);
	return name === 'stage' ? 'err' : 'ok';
});
check(
	'TEST ALL tests Z and the stage first and stops before the gantry when one fails',
	json(tested) === json(['z_axis', 'stage']) && stopped?.stoppedAt === 'stage'
);

check(
	'the extended-tool bypass is sent only when asked for',
	json(motorMoveBody(10)) === json({ position_mm: 10 }) &&
		json(motorMoveBody(10, { allowExtendedTool: false })) === json({ position_mm: 10 }) &&
		motorMoveBody(10, { allowExtendedTool: true }).allow_extended_tool === true &&
		motorHomePath('y_axis', { allowExtendedTool: false }).includes('allow_extended_tool') === false &&
		motorHomePath('y_axis', { allowExtendedTool: true }).endsWith('?allow_extended_tool=true')
);

console.log(out.join('\n'));
console.log(out.some((line) => line.startsWith('FAIL')) ? 'RESULT: failures' : 'RESULT: all pass');
process.exitCode = out.some((line) => line.startsWith('FAIL')) ? 1 : 0;
