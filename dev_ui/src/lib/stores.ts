import { writable } from 'svelte/store';

export type WorkerStatusPayload = {
	robot_status?: Record<string, unknown> | null;
	running?: boolean;
	current_command?: Record<string, unknown> | null;
	queue_length?: number;
	error_queue?: Array<Record<string, unknown>>;
	queued_operations?: Array<{ command?: Record<string, unknown>; timestamp?: string }>;
	is_emergency_stopped?: boolean;
	emergency_stop_reason?: string | null;
	// 'remote_stop' for a remote stop, 'emergency_stop' for the physical button
	emergency_stop_code?: string | null;
	needs_home?: boolean;
	needs_home_reason?: string | null;
	needs_home_axes?: string[];
};

export type RobotInitComponent = {
	component: string;
	phase: string;
	detail: string;
	reason: string | null;
	code: string | null;
	params: Record<string, string | number> | null;
	updated_at: number | null;
};

export type RobotInitState = {
	phase: string;
	error: string | null;
	error_code: string | null;
	error_params: Record<string, string | number> | null;
	components: RobotInitComponent[];
};

export const robotStatus = writable<WorkerStatusPayload | null>(null);
export const robotStatusError = writable('');
export const robotInit = writable<RobotInitState | null>(null);
