export type MotorMove = { name: string; positionMm: number };

// A tray on the tool can carry an item: Z leaves before the stage on the way in, the stage goes
// out before Z on the way out, and the gantry only moves with both pulled in.
export function orderSectionMoves(
	moves: MotorMove[],
	currentMm: Record<string, number | undefined>
): MotorMove[] | { unknown: string } {
	const retracts: MotorMove[] = [];
	const others: MotorMove[] = [];
	const extends_: MotorMove[] = [];

	for (const name of ['z_axis', 'stage']) {
		const move = moves.find((m) => m.name === name);

		if (move === undefined) {
			continue;
		}

		const current = currentMm[name];

		if (current === undefined) {
			return { unknown: name };
		}

		(move.positionMm > current ? extends_ : retracts).push(move);
	}

	for (const move of moves) {
		if (move.name !== 'z_axis' && move.name !== 'stage') {
			others.push(move);
		}
	}

	return [...retracts, ...others, ...extends_.reverse()];
}

// The tool's own home sequence: Z and the stage pull in before X, rotate needs all three
// clear (and re-homes X itself), and Y goes last. The doors home once the tool is retracted.
// The cherry picker follows on its own bus: Z homes upward, then Y and X and the tube gripper,
// which all need Z up.
const HOME_ORDER = [
	'z_axis',
	'stage',
	'x_axis',
	'rotate',
	'y_axis',
	'door',
	'fridge_door',
	'cp_z',
	'cp_y',
	'cp_x',
	'cp_tube_gripper'
];

export function orderForHoming(motors: string[]): string[] {
	const rank = (name: string): number => {
		const index = HOME_ORDER.indexOf(name);
		return index === -1 ? HOME_ORDER.length : index;
	};

	return [...motors].sort((a, b) => rank(a) - rank(b) || a.localeCompare(b));
}

// Y travels past the stage and Z, so a y move or home waits for both to be homed and within
// this clearance; the backend guard (409 y_axis_tool_not_retracted) is the authority.
export const TOOL_RETRACTED_MAX_MM = 5;
const TOOL_AXES = ['z_axis', 'stage'];

// A missing reading fails closed. A needs-home without named axes is left to the backend guard,
// which reads each motor's homed flag: the worker keeps that state until a full home.
export function extendedToolAxes(
	configured: string[],
	currentMm: Record<string, number | undefined>,
	unhomedAxes: string[]
): string[] {
	return TOOL_AXES.filter((name) => {
		if (configured.includes(name) === false) {
			return false;
		}

		const current = currentMm[name];

		return (
			unhomedAxes.includes(name) ||
			current === undefined ||
			Number.isFinite(current) === false ||
			current > TOOL_RETRACTED_MAX_MM
		);
	});
}

export type MotorTestOutcome = 'ok' | 'err' | 'cancelled';

// Tests run in home order, so Y only moves after Z and the stage passed (and ended homed).
// A failed tool axis or a cancelled confirmation stops the run before any later motor moves.
export async function runMotorTests(
	motors: string[],
	testMotor: (name: string) => Promise<MotorTestOutcome>
): Promise<{ stoppedAt: string; outcome: MotorTestOutcome } | null> {
	for (const name of orderForHoming(motors)) {
		const outcome = await testMotor(name);

		if (outcome === 'cancelled' || (outcome === 'err' && TOOL_AXES.includes(name))) {
			return { stoppedAt: name, outcome };
		}
	}

	return null;
}

// allowCrashed: the operator confirmed a deliberate jog out of a crash.
export type ExtendedToolOption = { allowExtendedTool?: boolean; allowCrashed?: boolean };

export function motorMoveBody(positionMm: number, options?: ExtendedToolOption): Record<string, unknown> {
	const body: Record<string, unknown> = { position_mm: positionMm };

	if (options?.allowExtendedTool === true) {
		body.allow_extended_tool = true;
	}

	if (options?.allowCrashed === true) {
		body.allow_crashed = true;
	}

	return body;
}

export function motorHomePath(motorName: string, options?: ExtendedToolOption): string {
	const path = `/robot/debug/motors/${motorName}/home`;
	return options?.allowExtendedTool === true ? `${path}?allow_extended_tool=true` : path;
}
