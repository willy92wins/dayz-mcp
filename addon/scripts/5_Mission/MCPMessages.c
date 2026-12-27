const string MCP_BRIDGE_VERSION = "13";
const float MCP_ARG_FLOAT_UNSET = float.MAX;
const int MCP_FIXTURE_SEQ_UNSET = -2147483647;

class MCPConfig
{
	string url;
	string key;
	float pollHz;
	string instance;
	// B1: "test" only when the harness wrote this config for a test run;
	// anything else (or no config) keeps godmode and its refill off.
	string profile;
};

// ui_dialog wire field. Key is default_text; default is reserved in Enforce.
class MCPDialogField
{
	string id;
	string label;
	bool required;
	string default_text;
};

class MCPDialogValue
{
	string id;
	string value;
};

class MCPDialogResult
{
	string state;
	string dismissed_by;
	string choice;
	ref array<ref MCPDialogValue> values;
	string reason;
	float elapsed_s;

	void MCPDialogResult()
	{
		values = new array<ref MCPDialogValue>();
	}
};

// loadout_get / loadout_apply row (fb99, 220f): one item of a loadout. The
// tool flattens the loadout tree into these rows (tools/dayz_mcp/loadout.py)
// and the bridge reads a target back into the same rows. dest is attachment,
// cargo or hands. slot is the attachment slot name, "" for cargo and hands.
// parent is the index of the row this item goes into, -1 for the target
// itself; a parent row always comes before its children. Every key travels in
// every row: an absent parent would read 0, which is a row index.
class MCPLoadoutItem
{
	string type;
	string slot;
	string dest;
	int parent;
};

// world_spawn_batch item (7f5d). An absent key reads 0 or false, as in MCPArgs
// below. type, pos, flags and rotation are world_spawn's. ground true puts the
// item on the ground surface_query reads, in place of pos[1]; ypr_set true turns
// it to ypr ([yaw, pitch, roll] in degrees) once it exists.
class MCPSpawnBatchItem
{
	string type;
	ref array<float> pos;
	int flags;
	int rotation;
	bool ground;
	ref array<float> ypr;
	bool ypr_set;

	void MCPSpawnBatchItem()
	{
		pos = new array<float>();
		ypr = new array<float>();
	}
};

// camera_path_play key (d026). t is seconds from the start of the path;
// cam_orientation [yaw, pitch, roll] in degrees or look_at [x, y, z], the same
// one on every key, and the other absent; fov in radians on every key or on
// none; an absent fov reads 0 (MCPCameraPath.Load).
class MCPPathKey
{
	float t;
	ref array<float> cam_pos;
	ref array<float> cam_orientation;
	ref array<float> look_at;
	float fov;
};

// lease_close census rows (plan §2.16). No constructor defaults: a field the
// bridge does not write must read as 0 or empty, never as an invented value.
class MCPLeaseCloseEntry
{
	string name;
	string state;
	string reason;
};

class MCPLeaseCloseFloor
{
	int net_low;
	int net_high;
	int conn_gen;
	int move_id;
	int weapon_id;
	int look_id;
};

class MCPLeaseCloseCensus
{
	string generation;
	string lease_id;
	string peer;
	string state;
	ref array<ref MCPLeaseCloseEntry> entries;
	int move_floor;
	int weapon_floor;
	int look_floor;
	int conn_gen;
	int net_low;
	int net_high;
	ref array<ref MCPLeaseCloseFloor> floors;

	void MCPLeaseCloseCensus()
	{
		entries = new array<ref MCPLeaseCloseEntry>();
		floors = new array<ref MCPLeaseCloseFloor>();
	}
};

// One damage zone of a Transport, as GetDamageZones names it and GetHealth01 reads it.
class MCPZoneHealth
{
	string zone;
	float health01;
};

// One adapter field read. Exactly one of the value slots is the declared type.
class MCPModValue
{
	string field;
	string type;
	float float_value;
	int int_value;
	bool bool_value;
	string string_value;
};

// One adapter field that was not read. reason is class_mismatch or read_failed.
class MCPModError
{
	string field;
	string reason;
};

// One field the telemetry_read caller asked the bridge to read, by var or by getter.
class MCPModFieldSpec
{
	string name;
	string var;
	string getter;
	string type;
};

// Command args. A key absent from the command JSON reaches the handler as 0 or
// false, not as the constructor value (fb-20260930-065425-8779: an object_anim
// read wrote phase 0 and a partial world_weather_set zeroed the other levels).
// So a value that must be left alone when absent travels with a bool <field>_set,
// true beside the value. An absent flag reads false and the value is not read.
// An absent array may arrive as an empty array. The bridge treats an empty mod list as not sent.
class MCPArgs
{
	string type;
	ref array<float> pos;
	ref array<float> from;
	ref array<float> to;
	int flags;
	int rotation;
	int seat;
	int component;
	float throttle;
	float steer;
	float brake;
	float handbrake;
	float hold_ttl_s;
	float duration;
	float radius;
	string method;
	string intersect;
	string ignore;
	string mode;
	string trace_id;
	int cursor;
	int limit;
	int sample_hz;
	int max_samples;
	string path;
	string root;
	bool bubble;
	string text;
	int button;
	int dik;
	int max_lines;
	int camera;
	float fov;
	ref array<float> cam_pos;
	ref array<float> cam_orientation;
	ref array<float> cam_matrix;
	string cam_mode;
	ref array<float> look_at;
	int settle_ticks;
	string capture_scale;
	int max_tokens;
	int year;
	int month;
	int day;
	int hour;
	int minute;
	float time_multiplier;
	float overcast;
	float rain;
	float fog;
	// Presence of the four values above (see the class comment).
	bool time_multiplier_set;
	bool overcast_set;
	bool rain_set;
	bool fog_set;
	float time;
	float min_duration;
	string expr;
	string main_fn;
	int object_id;
	float show_time;
	string title;
	string detail;
	string icon;
	// F3.1 surface_query
	float x;
	float z;
	// F3.4 object_anim. phase_set true writes phase; false (absent) only reads.
	string source;
	float phase;
	bool phase_set;
	// F3.5 inventory_give / b256 inventory_attach
	string classname;
	string dest;
	string slot;
	// inventory_give magazine fill (3b83). ammo_set true asks for
	// ServerSetAmmoCount on the created magazine; false, which is what an
	// absent key arrives as, leaves it as created (see the class comment).
	int ammo;
	bool ammo_set;
	// weapon_load (#547): the magazine to attach, a classname. Empty takes the
	// weapon's own highest-capacity one (GetMaxMagazineTypeName, weapon.c:274).
	// ammo and ammo_set above carry the round count to leave in it, and 0 is
	// an answer: an empty magazine and nothing chambered.
	string magazine;
	// F3.6 object_inspect — memory-point / bounding_center names
	ref array<string> want;
	// anim_timeline: animation source names read from the item in hands.
	// Up to 8, printable ASCII, 1..64 chars each; empty is valid.
	ref array<string> sources;
	// Optional player identity (GetPlainId). Empty = first human / broadcast.
	string uid;
	// input_describe: UAInput name. Empty on every other command.
	string name;
	// input_override (fb-20261225-120009-4a2a): the actions and the value of
	// each, parallel arrays of the same length, at least one entry. Read by
	// DispatchInputOverride only; refused there when absent, short or mismatched.
	ref array<string> input_names;
	ref array<float> input_values;
	// action_use: ActionBase typename (Type().ToString()), e.g. LFPG_ActionOpenBTCAtm.
	string action;
	// action_use_target: hands or self. action_use: empty or world.
	string target;
	// action_use_door. Enforce ints default to 0, and 0 is a valid door, so
	// the command name, not this field, turns door mode on.
	int door_index;
	// action_use_component. 0 is a valid component, so the command name, not
	// this field, turns component mode on. cursor_pos is the world-space
	// point the action measures; absent JSON leaves the array null.
	int component_index;
	ref array<float> cursor_pos;
	// ui_dialog (wire v1.1). title is reused above. kind is this class only.
	string kind;
	string message;
	float timeout_s;
	ref array<ref MCPDialogField> fields;
	// action_hold. selector is world, hands, self, door or component.
	// door_index_set / component_index_set are required for those selectors:
	// a missing Enforce int arrives as 0, which is a real index.
	string selector;
	float hold_timeout_s;
	string hold_id;
	bool door_index_set;
	bool component_index_set;

	// F3.7 infected_drive - heading in DEGREES (bridge converts to radians).
	// Unless mode is release, both flags must be true (see the class comment).
	float heading;
	float speed;
	bool heading_set;
	bool speed_set;
	// weapon_raise. False lowers at once. Other commands leave this false.
	bool raised;
	// weapon_aim. Absolute value capped at MCPWeaponControl.AIM_CHANGE_ABS_MAX.
	float dx;
	float dy;
	// input_trigger (e1ae). trigger_kind is key, trigger_edge is click, hold,
	// press or release and trigger_entry is game or mission. dik is the key
	// code. hold_s travels only with the hold edge and hold_ttl_s only with
	// the press edge; an absent key reads 0, which the bridge refuses (see the
	// class comment). kind=input goes out on input_override instead.
	string trigger_kind;
	string trigger_edge;
	string trigger_entry;
	float hold_s;
	// world_spawn economy lifetime override in seconds (fb-20260930-080543-bd28).
	// lifetime_s_set true sets it on the spawned entity; false, which is what an
	// absent key arrives as, leaves the economy lifetime alone (see the class comment).
	float lifetime_s;
	bool lifetime_s_set;
	// player_move (c1cb). mode is hold, press or release (phase is object_anim's
	// float). speed (1 walk, 2 jog, 3 sprint), heading (compass degrees, 0 north),
	// to, radius (the arrive radius), hold_s and hold_ttl_s are reused without
	// their _set flags: each phase and direction travels as one exact shape and
	// the bridge refuses the 0 an absent key reads as. direction is angle,
	// heading or to, and angle_deg the relative angle of direction angle.
	string direction;
	float angle_deg;
	// player_heal: true also fills water and energy to their maximum. The tool
	// always sends it; an absent key reads false, the heal without the refill.
	bool full;
	// player_godmode: the state to set, true for godmode on. The tool always
	// sends it; an absent key reads false, which is vanilla damage.
	bool godmode;
	// bot_start: seconds the server keeps the debug action running. An absent
	// key reads 0, which the bridge refuses. bot_stop does not read it.
	float bot_ttl_s;
	// action_cursor_ids. Parallel network pairs. run_token is echoed.
	ref array<int> net_low;
	ref array<int> net_high;
	string run_token;
	// player_look_at_release: the command id that owns the aim overrides.
	// camera_path_release (d026): the command id of the play to stop.
	// survivor_drive_release (c801): the id of the drive command to drop, with
	// object_id, its survivor.
	int command_id;
	// loadout_apply (220f): the rows to create, in apply order. object_id and
	// uid above select the target.
	ref array<ref MCPLoadoutItem> loadout_items;
	// player_view_set: first or third. An absent key reads "", which the
	// bridge refuses (bad_args). Empty on every other command.
	string view;
	// player_set_stance: erect, crouch or prone. The tool always sends it;
	// an absent key reads "", which the bridge refuses (bad_args).
	string stance;
	// player_set_stance: if true, request the vanilla unconsciousness
	// juncture (DayZPlayerSyncJunctures.SendPlayerUnconsciousness, false)
	// before the stance change. The tool always sends it; an absent key
	// reads false, which refuses a still-unconscious body.
	bool recover;
	// inventory_move (fb-20261024-212316-17fa). 0 means no target.
	int item_object_id;
	int target_object_id;
	string op;
	string authority;
	// server_perf: seconds of the measured window, 1 to 60. An absent key
	// reads 0, which the bridge refuses.
	float window_s;
	// nav_path_query: how far SampleNavmeshPosition looks around from and to
	// (both reused above), above 0 and at most 50 m. An absent key reads 0,
	// which the bridge refuses. players_visibility reuses pos and radius, the
	// size of what is hidden (0 a point); the tool always sends both.
	float snap_radius;
	// 165a / 7f5d: world_spawn and world_spawn_batch register what they create
	// under scene_id, and empty (what an absent key reads) is no scene.
	// scene_entities and scene_clear name the scene they read or clear.
	string scene_id;
	// world_spawn_batch: the items of one command, all created in the tick that
	// dispatches it. The tool sends a longer list as several commands.
	ref array<ref MCPSpawnBatchItem> items;
	// object_set_health (inbox c703). health01 is a fraction of the zone's
	// maximum Health, in [0, 1]. An absent zone reads "" (global health).
	float health01;
	string zone;
	// actor_emote (36fa): a catalog name or end, and the seconds its job watches
	// m_bEmoteIsPlaying. The tool always sends both; an absent wait_s reads 0,
	// which the bridge refuses. survivor_drive (c801) reuses object_id, heading,
	// speed, their _set flags and mode above.
	string emote;
	float wait_s;
	// camera_path_play (d026). mode is play, state or stop; keys and easing
	// (linear or smooth) travel with play only. path_id is an optional label of
	// up to 64 characters from A-Z a-z 0-9 _ -, empty for none.
	ref array<ref MCPPathKey> keys;
	string easing;
	string path_id;
	// camera_set_focus (702f): camera_set plus CGame.OverrideDOF. The command
	// name, not these fields, turns focus on; all five always travel with it.
	float focus_distance;
	float focus_blur;
	float focus_length;
	float focus_length_near;
	float focus_depth_offset;
	// hud_set (f427). The tool always sends it; an absent key reads false.
	bool visible;
	// chat_read: return lines and drops with seq above marker (0 reads the whole ring).
	// max_lines above is reused.
	int marker;
	// ui_menu_set (d4b4): a name in the closed menu table of MCPClientBridge
	// (UiMenuId) and the requested state. The tool and the ingress always
	// send and require both, so Enforce sees a real bool here; a hand-made
	// command without open is outside that frontier and reads false.
	string menu;
	bool open;
	// ui_map_set (d4b4): scale and center ([x, z] in world metres), each
	// optional and at least one present. An absent scale reads the unset
	// sentinel below and an absent center the empty array the constructor
	// makes, so neither needs a _set flag on the wire.
	float scale;
	ref array<float> center;
	// lease_close / lease_close_client (§2.16). close_floors travels only on
	// the server close; an absent key leaves the array empty.
	string close_generation;
	string close_lease_id;
	ref array<ref MCPLeaseCloseFloor> close_floors;
	// dev_free_camera_set (beb3): the free camera state to set, true for on. The
	// tool always sends it and the daemon refuses a command without it; an
	// absent key reads false.
	bool active;
	// player_respawn_survivor only: the vanilla survivor type to pin.
	string survivor_type;
	// players_kinematics: optional list of up to 16 player uids (GetPlainId).
	// Empty means sample every connected living player with an identity.
	// players_los_cone reuses uids (1 to 4 observer uids) and radius.
	ref array<string> uids;
	// players_los_cone: half-cone yaw angle in degrees, strictly above 0 and
	// at most LOS_CONE_HALF_YAW_MAX_DEG. An absent key reads 0, which the bridge refuses.
	float half_yaw_deg;
	// telemetry_read object_at, only when a mod adapter asked. An absent array may arrive empty; the bridge treats an empty mod list as not sent.
	ref array<string> mod_classes;
	ref array<ref MCPModFieldSpec> mod_fields;

	void MCPArgs()
	{
		pos = new array<float>();
		from = new array<float>();
		to = new array<float>();
		cam_pos = new array<float>();
		cam_orientation = new array<float>();
		cam_matrix = new array<float>();
		look_at = new array<float>();
		want = new array<string>();
		sources = new array<string>();
		input_names = new array<string>();
		input_values = new array<float>();
		uids = new array<string>();
		fields = new array<ref MCPDialogField>();
		loadout_items = new array<ref MCPLoadoutItem>();
		keys = new array<ref MCPPathKey>();
		net_low = new array<int>();
		net_high = new array<int>();
		close_floors = new array<ref MCPLeaseCloseFloor>();
		items = new array<ref MCPSpawnBatchItem>();
		center = new array<float>();
		scale = MCP_ARG_FLOAT_UNSET;
		component = -1;
		dik = -1;
		limit = 64;
		sample_hz = 20;
		max_samples = 4096;
		hold_ttl_s = 0.0;
		// Second guard only: every reader tests the _set flag first, and the server's
		// IsFiniteFloat refuses float.MAX if a flag ever arrives without its value.
		time_multiplier = MCP_ARG_FLOAT_UNSET;
		overcast = MCP_ARG_FLOAT_UNSET;
		rain = MCP_ARG_FLOAT_UNSET;
		fog = MCP_ARG_FLOAT_UNSET;
		phase = MCP_ARG_FLOAT_UNSET;
		timeout_s = 0.0;
		heading = MCP_ARG_FLOAT_UNSET;
		speed = MCP_ARG_FLOAT_UNSET;
		lifetime_s = MCP_ARG_FLOAT_UNSET;
	}
};

class MCPCommand
{
	int id;
	string cmd;
	ref MCPArgs args;
};

class MCPCommandBatch
{
	ref array<ref MCPCommand> commands;

	void MCPCommandBatch()
	{
		commands = new array<ref MCPCommand>();
	}
};

// godmode, here and in MCPAllPlayer, is MCPGodmode.IsOn: GetAllowDamage() false
// on the server's body (MCP_PlayerCare.c). water and energy are that body's
// stats as player_heal reads them (MCPPlayerVitals), 0 to 5000 (inbox fb98).
class MCPPlayerState
{
	string name;
	ref array<float> pos;
	bool godmode;
	float water;
	float energy;
	ref array<ref MCPPlayerTriggerInside> triggers;
	ref array<ref MCPPlayerTriggerEvent> trigger_events;
	int trigger_run;
	int trigger_seq;
	int trigger_evicted_seq;

	void MCPPlayerState()
	{
		pos = new array<float>();
		triggers = new array<ref MCPPlayerTriggerInside>();
		trigger_events = new array<ref MCPPlayerTriggerEvent>();
	}
};

class MCPAllPlayer
{
	string uid;
	string name;
	ref array<float> pos;
	float health;
	bool in_vehicle;
	bool godmode;

	void MCPAllPlayer()
	{
		pos = new array<float>();
	}
};

class MCPRaycastHit
{
	bool hit;
	string method;
	ref array<float> pos;
	ref array<float> normal;
	float distance;
	string object_type;
	string object_class;
	string parent_type;
	int component;
	int hier_level;
	string surface_name;
	string surface_type;
	bool entry;
	bool exit;
	// True when the excluded player's contacts used every recast before the ray
	// reached to, or a cast proved nothing (gap_unverified): hit is false but
	// the line is not known to be clear.
	bool budget_exhausted;
	// Engine casts after the first: the recasts past the excluded player's
	// contacts (0 without one); the engine casts of this
	// ray are recasts + 1.
	int recasts;
	// True when a cast returned only objects of the excluded player that the ray
	// already excluded (bullet: one already met): it proved nothing, so the ray
	// is not verified (budget_exhausted is true too), never a clear line.
	bool gap_unverified;

	void MCPRaycastHit()
	{
		pos = new array<float>();
		normal = new array<float>();
	}
};

class MCPTelemetryFixtureLine
{
	string fixture_id;
	float value;
	int seq;

	void MCPTelemetryFixtureLine()
	{
		Reset();
	}

	void Reset()
	{
		fixture_id = "";
		value = float.MAX;
		seq = MCP_FIXTURE_SEQ_UNSET;
	}
};

class MCPTelemetry
{
	string mode;
	bool found;
	string type;
	string class_name;
	ref array<float> pos;
	ref array<float> orientation;
	ref array<float> direction;
	ref array<float> velocity;
	float health01;
	int attachment_count;
	int cargo_count;
	ref array<string> items;
	ref array<string> attachment_items;
	ref array<string> cargo_items;
	int items_total;
	bool items_truncated;
	ref array<string> declared_slots;
	bool engine_on_server;
	float speedo;
	int wheel_count;
	float fuel_fraction;
	bool lights_on_server;
	string path;
	int line_count_read;
	ref MCPTelemetryFixtureLine last_valid;
	string parse_error;
	bool transport;
	float agl;
	ref array<float> angular_velocity;
	ref array<int> persistent_id;
	ref array<ref MCPZoneHealth> zones;
	int crew_size;
	ref array<int> crew;
	ref array<ref MCPModValue> mod;
	ref array<ref MCPModError> mod_errors;

	void MCPTelemetry()
	{
		pos = new array<float>();
		orientation = new array<float>();
		direction = new array<float>();
		velocity = new array<float>();
		items = new array<string>();
		attachment_items = new array<string>();
		cargo_items = new array<string>();
		declared_slots = new array<string>();
		last_valid = new MCPTelemetryFixtureLine();
		angular_velocity = new array<float>();
		persistent_id = new array<int>();
		zones = new array<ref MCPZoneHealth>();
		crew = new array<int>();
		mod = new array<ref MCPModValue>();
		mod_errors = new array<ref MCPModError>();
	}
};

class MCPCamera
{
	bool ok;
	string applied_mode;
	ref array<float> pos;
	ref array<float> matrix;
	ref array<float> dir;
	float fov;
	bool interpolation_complete;
	bool viewport_moved;
	string view;
	string error;

	void MCPCamera()
	{
		pos = new array<float>();
		matrix = new array<float>();
		dir = new array<float>();
	}
};

class MCPApplied
{
	int year;
	int month;
	int day;
	int hour;
	int minute;
	float overcast_actual;
	float rain_actual;
	float fog_actual;
	float overcast_forecast;
	float rain_forecast;
	float fog_forecast;
};

class MCPSeatCondition
{
	int crew_index;
	bool crew_can_get_through;
	bool area_free;
	bool occupied;
	bool reachable;
};

class MCPGetInCondition
{
	bool available;
	bool partial;
	int crew_size;
	int component_crew_index;
	string first_block;
	ref array<ref MCPSeatCondition> per_seat;

	void MCPGetInCondition()
	{
		per_seat = new array<ref MCPSeatCondition>();
	}
};

// F3.6: one memory-point answer. Absent points keep ok:true with exists:false.
class MCPMemoryPoint
{
	string name;
	bool exists;
	ref array<float> pos;

	void MCPMemoryPoint()
	{
		pos = new array<float>();
	}
};

// entities_query row. type is Object.GetType(); classname is Object.ClassName().
class MCPEntityHit
{
	string type;
	string classname;
	bool has_cargo;
	ref array<float> pos;
	float distance;

	void MCPEntityHit()
	{
		pos = new array<float>();
	}
};

// weapon_state muzzle row. magazine_ammo is 0 when no magazine is attached.
class MCPWeaponMuzzleState
{
	int index;
	bool chamber_empty;
	bool chamber_fired_out;
	bool magazine_present;
	int magazine_ammo;
	int internal_cartridges;
};

// weapon_state payload. shots is the server EEFired tally (MCP_Weapon.c).
class MCPWeaponState
{
	int muzzle_index;
	int mode_index;
	string mode_name;
	bool jammed;
	int shots;
	ref array<ref MCPWeaponMuzzleState> muzzles;

	void MCPWeaponState()
	{
		muzzle_index = -1;
		mode_index = -1;
		mode_name = "";
		muzzles = new array<ref MCPWeaponMuzzleState>();
	}
};

// F3.6 object_inspect payload. bounding_center is model-local (GetBoundingCenter).
// With want quantity, has_quantity is true for an ItemBase whose HasQuantity() is
// true, and quantity and quantity_max are its GetQuantity() and GetQuantityMax();
// otherwise they stay false and 0 (inbox fb98).
class MCPObjectInspect
{
	string type;
	ref array<float> bounding_center;
	bool has_bounding_center;
	ref array<ref MCPMemoryPoint> memory_points;
	bool has_quantity;
	float quantity;
	float quantity_max;

	void MCPObjectInspect()
	{
		bounding_center = new array<float>();
		memory_points = new array<ref MCPMemoryPoint>();
		has_bounding_center = false;
		has_quantity = false;
	}
};

// object_set_health reply (inbox c703). Health fraction and level before and after.
class MCPObjectHealth
{
	string type;
	string zone;
	string slot;
	float health01_requested;
	float health01_before;
	float health01_after;
	int health_level_before;
	int health_level_after;
};

// One widget in a client UI walk. text_readable is false when the proto has no getter.
class MCPUiNode
{
	string name;
	string type;
	int user_id;
	bool visible;
	bool visible_hierarchy;
	bool disabled;
	bool ignore_pointer;
	int color;
	float screen_x;
	float screen_y;
	float screen_w;
	float screen_h;
	string text;
	bool text_readable;
};

class MCPUiSnapshot
{
	ref array<ref MCPUiNode> nodes;

	void MCPUiSnapshot()
	{
		nodes = new array<ref MCPUiNode>();
	}
};

class MCPUiRequestEcho
{
	string requested_path;
	string requested_root;
	string requested_text;
	string matched_path;
};

// One event of a ui_click handler walk; mode="complete" reports three of them.
// handler is the class that consumed it, else the first one that received it,
// else "" when the walk found no handler. received counts the handlers that got
// it: one at most without bubble.
class MCPUiClickPhase
{
	string phase;
	string handler;
	bool consumed;
	int received;
};

// ui_click mode="complete" read-back. x and y are the rounded centre of the
// target's screen box, the point every phase got; bubble echoes the request.
// phases holds down, up and click in the order they ran.
class MCPUiClickSequence
{
	int x;
	int y;
	bool bubble;
	ref array<ref MCPUiClickPhase> phases;

	void MCPUiClickSequence()
	{
		phases = new array<ref MCPUiClickPhase>();
	}
};

// dest and slot name where the item was created. item_object_id is that item's
// same-run registry id (the inventory_attach command id). It is not the
// destination owner: MCPResult.object_id stays the owner. 0 means unset.
class MCPInventoryAttachReceipt
{
	string dest;
	string slot;
	int item_object_id;
};

// input_describe: one key of the selected alternative. index is BindKeyCount's index.
class MCPInputKey
{
	int index;
	int key_code;
	int device;
};

// input_describe probe. Raw UAInput / UAInputAPI values for one non-null
// GetInputByName hit, including the shared placeholder whose index is -1.
// Published so a caller can see why exists is false (ficha 4f50). Not a verdict.
class MCPInputProbe
{
	int input_id;
	int name_hash;
	int name_string_hash;
	bool by_id_found;
	bool by_id_same_hash;
	bool in_active_inputs;
};

// input_describe payload. exists is true only when GetInputByName returns non-null
// and input.ID() >= 0 (uainput.c:25, the input index). In 1.29 an unknown name
// returns a shared placeholder whose index is -1, so exists is false and
// binding_count, locked, conflict_count and keys stay at their defaults.
// probe is published on the non-null path,
// including that placeholder, so a caller can see why exists is false. probe is
// left unset when GetInputByName returns null, so none of its fields are present.
// binding_count, locked, conflict_count and keys are meaningful only when
// exists is true.
class MCPInputDescribe
{
	bool exists;
	int binding_count;
	bool locked;
	int conflict_count;
	ref array<ref MCPInputKey> keys;
	ref MCPInputProbe probe;

	void MCPInputDescribe()
	{
		keys = new array<ref MCPInputKey>();
	}
};

// object_doors: one Building door index. Flags are the engine door predicates.
class MCPDoorState
{
	int index;
	bool open;
	bool opening;
	bool opening_ajar;
	bool opened;
	bool ajar;
	bool closing;
	bool closed;
	bool locked;
	// World position from Building.GetDoorSoundPos for this door index.
	ref array<float> pos;

	void MCPDoorState()
	{
		pos = new array<float>();
	}
};

// Read-back for weapon_raise, weapon_aim, weapon_fire and weapon_sights.
// Angles are the raw vanilla numbers. GetBaseAimingAngleLR/UD and the aim
// overrides do not name a unit. aim_change_* are GetAimChange components
// (human.c:31 documents that vector as radians) in index order.
class MCPWeaponAction
{
	string verb;
	bool raised;
	bool input_raised;
	float expires_at;
	float hold_ttl_s;
	float aim_lr_before;
	float aim_ud_before;
	float aim_lr_after;
	float aim_ud_after;
	float aim_change_0;
	float aim_change_1;
	float aim_change_2;
	bool accepted;
	string reason;
	bool ironsights;
	bool optics;
	string mode;

	void SetFireReason(string value)
	{
		reason = value;
	}
};

// object_doors payload. door_count is GetDoorCount. doors is empty when the
// count is outside the read cap (the result error names that refusal).
class MCPBuildingDoors
{
	int door_count;
	ref array<ref MCPDoorState> doors;

	void MCPBuildingDoors()
	{
		doors = new array<ref MCPDoorState>();
	}
};

// vehicle_door payload. phase and state are read before any write; phase_reply
// and state_reply in the same tick after it. state and state_reply are
// GetCarDoorsState as open, closed or missing. slot is the door part's
// attachment slot (on door_missing, the empty crew-door slot); pos is the world
// position of selection on the door part. component_index stays -1 and
// phase_requested -1.0 unless set. Primitives only: no entity reference.
class MCPVehicleDoor
{
	string source;
	string mode;
	string slot;
	string door_type;
	string selection;
	int component_index;
	float phase;
	string state;
	bool written;
	float phase_requested;
	float phase_reply;
	string state_reply;
	bool is_authority_owner;
	float tick_time_s;
	ref array<float> pos;

	void MCPVehicleDoor()
	{
		component_index = -1;
		phase_requested = -1.0;
		pos = new array<float>();
	}
};

// input_trigger (kind key) and input_override replies (e1ae part 2,
// fb-20261225-120009-4a2a). For the key: kind, entry, phase and dik echo
// the request; delivered_press and delivered_release say the bridge called
// OnKeyPress and OnKeyRelease; the handlers return nothing, so neither says
// a handler consumed the key. press_tick and release_tick count client
// bridge OnTick calls; release_due_s (the scheduled release of a hold or
// press) and tick_time_s (the dispatch) are client GetTickTime seconds.
// released_by is phase, ttl, restore, player_changed or shutdown. menu_open
// is UIManager.GetMenu at dispatch. For an input override: kind is input,
// entry stays empty, inputs holds one reading per action (see
// MCPInputOverrideReading), and window_active is GetGame().IsAppActive when
// the readings were taken. -1 marks an unset dik, id, tick or time.
// Primitives only: no entity reference.
class MCPInputTrigger
{
	string kind;
	string entry;
	string phase;
	int dik;
	bool delivered_press;
	bool delivered_release;
	int press_tick;
	int release_tick;
	float release_due_s;
	float tick_time_s;
	string released_by;
	bool menu_open;
	bool window_active;
	ref array<ref MCPInputOverrideReading> inputs;

	void MCPInputTrigger()
	{
		dik = -1;
		press_tick = -1;
		release_tick = -1;
		release_due_s = -1.0;
		tick_time_s = -1.0;
		inputs = new array<ref MCPInputOverrideReading>();
	}
};

// One action of an input_override answer (fb-20261225-120009-4a2a). name and
// input_id are the resolved UAInput; value is what the call asked for;
// synced and synced_any_focus are UAInterface.SyncedValue(name) and
// SyncedValue(name, false) (the default focus check, and none); local_value
// is UAInput.LocalValue() (local alone is a reserved word in Enforce
// Script). Whether an override reaches any of them is not measured. -1
// marks an id or a reading not taken. Primitives only: no entity
// reference.
class MCPInputOverrideReading
{
	string name;
	int input_id;
	float value;
	float synced;
	float synced_any_focus;
	float local_value;

	void MCPInputOverrideReading()
	{
		input_id = -1;
		value = -1.0;
		synced = -1.0;
		synced_any_focus = -1.0;
		local_value = -1.0;
	}
};

// player_move payload (c1cb). phase echoes the request. speed is walk, jog or
// sprint and speed_value the OverrideMovementSpeed value (1, 2, 3). direction is
// angle, heading or to, with angle_deg, heading_deg, or to and arrive_radius_m
// (the tool keeps only the fields of direction). move_id is the owner's id of
// the move, the one the server's script log names. start_pos and end_pos are
// the owner's PhysicsGetPositionWS at the start and at the release; distance_m
// is the horizontal distance between them. arrived means the move ended inside
// arrive_radius_m. released_by is hold, phase, ttl, arrived, restore,
// player_changed or shutdown. start_tick and release_tick count client bridge
// OnTick calls (the counter tick_dispatch and player_trace's tick report);
// start_tick_time_s, release_tick_time_s and release_due_s (the scheduled end)
// are client GetTickTime seconds, player_trace's monotonic_s. server_request is
// sent or unavailable. applied_angle_deg is the last angle passed to
// OverrideMovementAngle on the owner and command_ticks counts the owner's
// CommandHandler ticks that applied the overrides. -1 marks an unset id, tick,
// time or distance. Primitives only: no entity reference.
class MCPPlayerMove
{
	string phase;
	string speed;
	float speed_value;
	string direction;
	float angle_deg;
	float heading_deg;
	ref array<float> to;
	float arrive_radius_m;
	int move_id;
	ref array<float> start_pos;
	ref array<float> end_pos;
	float distance_m;
	bool arrived;
	string released_by;
	int start_tick;
	int release_tick;
	float start_tick_time_s;
	float release_tick_time_s;
	float release_due_s;
	string server_request;
	float applied_angle_deg;
	int command_ticks;

	void MCPPlayerMove()
	{
		to = new array<float>();
		start_pos = new array<float>();
		end_pos = new array<float>();
		move_id = -1;
		distance_m = -1.0;
		start_tick = -1;
		release_tick = -1;
		start_tick_time_s = -1.0;
		release_tick_time_s = -1.0;
		release_due_s = -1.0;
	}
};

// world_spawn lifetime read-back (fb-20260930-080543-bd28), assigned only when
// the command carried lifetime_s. remaining_s is GetLifetime() and max_s is
// GetLifetimeMax() (entityai.c:3377-3387), both read when the reply is built.
// Primitives only: no entity reference.
class MCPSpawnLifetime
{
	float remaining_s;
	float max_s;
};

// world_time_get read: the server's World.GetDate (world.c:33) when the reply
// is built, as the engine reports it. The tool carries a minute of 60 into the
// hour, as world_time_set does for its applied echo. World has no time
// multiplier getter, so none is carried. Primitives only: no entity reference.
class MCPWorldTime
{
	int year;
	int month;
	int day;
	int hour;
	int minute;
};

// player_heal vitals of the server's PlayerBase, read before and after the heal.
// health, blood and shock are GetHealth01 of the global zone (object.c:997), 1.0
// at the maximum. broken_legs is GetBrokenLegs() other than NO_BROKEN_LEGS
// (playerbase.c:3696-3699), a splinted leg included. bleeding_sources is
// GetBleedingSourceCount() (playerbase.c:7585-7588). water and energy are the
// stats' values, 0 to 5000 (playerstatspco.c:297-298). Primitives only.
class MCPPlayerVitals
{
	float health;
	float blood;
	float shock;
	bool broken_legs;
	bool unconscious;
	int bleeding_sources;
	float water;
	float energy;
};

// player_heal reply. full echoes the request and in_vehicle is IsInVehicle()
// before the heal (dayzplayerimplement.c:465-468): the vehicle command or a
// Transport parent. When a worn splint came off with the healed legs,
// splint_returned_to names where a new Splint item was found after the heal,
// inventory (the inventory or the hands) or ground, and splint_returned is then
// true; it is none, with splint_returned false, when no new Splint was found
// there: vanilla deletes the applied splint even when it cannot place the item.
// Both are false and "" when no splint came off
// (PlayerBase.MCPHealServer, MCP_PlayerCare.c). Primitives only: no entity reference.
class MCPPlayerHeal
{
	bool full;
	bool in_vehicle;
	bool splint_returned;
	string splint_returned_to;
	ref MCPPlayerVitals before;
	ref MCPPlayerVitals after;

	void MCPPlayerHeal()
	{
		before = new MCPPlayerVitals();
		after = new MCPPlayerVitals();
	}
};

// player_godmode reply: MCPGodmode.IsOn of the server's body before and after
// the switch, true for godmode on. Primitives only: no entity reference.
class MCPPlayerGodmode
{
	bool before;
	bool after;
};


// player_set_stance reply. requested is the closed stance name that was
// queued (erect, crouch or prone). applied is true when the two-sided
// apply was accepted (RPC/queue), not when GetMovementState already
// matches: that only updates on the next CommandHandler. before is the
// pre-apply snapshot. recover_requested echoes the request. The later
// observed= line is printed from CommandHandler, not this reply. Primitives
// only: no entity reference.
class MCPPlayerSetStance
{
	string uid;
	string requested;
	bool applied;
	bool recover_requested;
	string before;
};

// player_kill reply. health_* is GetHealth("", "") around SetHealth(0).
// alive_* is IsAlive() at those same reads. killed is true only when the body
// is dead and its health is not above zero. godmode_policy_preserved is true
// when the identity's remembered choice was not written. Primitives only.
class MCPPlayerKill
{
	string uid;
	float health_before;
	float health_after;
	bool alive_before;
	bool alive_after;
	bool killed;
	bool godmode_policy_preserved;
};

// bot_start / bot_stop reply. started is the FSM accept bit. stopped is false
// on an idempotent stop of an idle dummy. released_by names stop, ttl, death,
// deleted, shutdown or idle. Primitives only.
class MCPBotReport
{
	int object_id;
	string action;
	bool started;
	float ttl_s;
	bool stopped;
	string released_by;
};

class MCPCursorRef
{
	bool present;
	string classname;
	ref array<float> pos;
	int net_low;
	int net_high;

	void MCPCursorRef()
	{
		pos = new array<float>();
	}
};

class MCPCursorTarget
{
	bool present;
	ref MCPCursorRef object_ref;
	ref MCPCursorRef parent_ref;
	int component_index;
	ref array<float> cursor_pos;

	void MCPCursorTarget()
	{
		object_ref = new MCPCursorRef();
		parent_ref = new MCPCursorRef();
		cursor_pos = new array<float>();
		component_index = -1;
	}
};

class MCPCursorSlot
{
	string slot;
	string action_class;
	string input_name;
	int count;
	string widget;
};

class MCPCursorWidget
{
	string name;
	bool exists;
	string path;
	string widget_type;
	bool visible;
	bool visible_hierarchy;
	float screen_x;
	float screen_y;
	float screen_w;
	float screen_h;
};

class MCPActionCursor
{
	int read_tick;
	int cursor_update_tick;
	string item_description_input;
	ref MCPCursorTarget manager_target;
	ref MCPCursorTarget cursor_target;
	ref MCPCursorRef display_object;
	ref array<ref MCPCursorSlot> manager_slots;
	ref array<ref MCPCursorSlot> cursor_slots;
	ref array<ref MCPCursorWidget> widgets;

	void MCPActionCursor()
	{
		manager_target = new MCPCursorTarget();
		cursor_target = new MCPCursorTarget();
		display_object = new MCPCursorRef();
		manager_slots = new array<ref MCPCursorSlot>();
		cursor_slots = new array<ref MCPCursorSlot>();
		widgets = new array<ref MCPCursorWidget>();
	}
};

class MCPLookAt
{
	bool converged;
	float error_initial_deg;
	float error_final_deg;
	int ticks;
	float duration_s;
	string pose;
	string termination;
	int stable_ticks;
	int hold_ticks;
	int pulses;
};

class MCPCursorIds
{
	ref array<int> object_ids;
	string run_token;

	void MCPCursorIds()
	{
		object_ids = new array<int>();
	}
};

// loadout_apply outcome of one request row, in request order. error is ""
// when ok, else unknown_type, slot_not_found, slot_occupied, cannot_attach,
// no_room or parent_failed (MCPBridge.CreateLoadoutItem).
class MCPLoadoutApplied
{
	bool ok;
	string error;
};

// loadout_get / loadout_apply reply. items is the target's inventory read
// after the verb, in MCPLoadoutItem rows. applied is loadout_apply's outcome
// per request row, empty for loadout_get. too_large is true when the read
// went past MCPBridge.LOADOUT_MAX_ITEMS rows or LOADOUT_MAX_DEPTH levels;
// items is then empty. Primitives only: no entity reference.
class MCPLoadout
{
	ref array<ref MCPLoadoutItem> items;
	ref array<ref MCPLoadoutApplied> applied;
	bool too_large;

	void MCPLoadout()
	{
		items = new array<ref MCPLoadoutItem>();
		applied = new array<ref MCPLoadoutApplied>();
	}
};

// inventory_move location the server read after the call. Unassigned until
// the verb has a location to report, including a timeout.
class MCPInventoryMove
{
	string op;
	string authority;
	string loc_type;
	int parent_object_id;
	string parent_type;
	string slot;
	float quantity;
};

// server_perf counts, read once after the window closes: one
// SceneGetEntitiesInBox pass over the map (dayzplayerutils.c:75), each entry
// it returns counted once, in the first class it matches in this order:
// players (a PlayerBase with a PlayerIdentity), ai (any other PlayerBase),
// infected (DayZInfected), animals (DayZAnimal), vehicles (Transport), items
// (InventoryItem). Primitives only: no entity reference.
class MCPServerPerfCounts
{
	int players;
	int ai;
	int infected;
	int animals;
	int vehicles;
	int items;
};

// players_visibility row, one per PlayerBase with a PlayerIdentity. uid is
// GetPlainId, as query_all_players names it. distance is head to pos. visible
// is in_fov and line_of_sight both. heading_deg is the compass heading in_fov
// is measured against (33c5), 0 when it cannot be read. Primitives only: no
// entity reference.
class MCPPlayerVisibility
{
	string uid;
	float distance;
	bool in_fov;
	bool line_of_sight;
	bool visible;
	float heading_deg;
};

// world_spawn_batch row (7f5d), one per item in input order: object_id when the
// item was created, otherwise error and the item's type.
class MCPSpawnBatchRow
{
	int index;
	bool ok;
	int object_id;
	string type;
	string error;
};

class MCPSpawnBatch
{
	string status;
	int created;
	int failed;
	ref array<ref MCPSpawnBatchRow> items;

	void MCPSpawnBatch()
	{
		items = new array<ref MCPSpawnBatchRow>();
	}
};

// scene_entities row (165a). pos is read when the reply is built and stays
// empty once the object is gone.
class MCPSceneEntity
{
	int object_id;
	string type;
	bool deleted;
	ref array<float> pos;

	void MCPSceneEntity()
	{
		pos = new array<float>();
	}
};

// scene_clear counts (5a21). error_ids are the objects counted in errors. On a
// scene_shared refusal only the pair that blocked it is set: carrier_id, of
// carrier_scene_id, carries carried_id, of carried_scene_id, at some depth.
class MCPSceneClear
{
	int deleted;
	int already_deleted;
	int errors;
	ref array<int> error_ids;
	int carrier_id;
	string carrier_scene_id;
	int carried_id;
	string carried_scene_id;

	void MCPSceneClear()
	{
		error_ids = new array<int>();
	}
};

// One object registered under a scene (165a). Not sent. obj is the object
// itself, which Enforce nulls once it is gone: the id alone can come to name a
// newer object, because the daemon restarts its ids at 1.
class MCPSceneEntry
{
	int object_id;
	string type;
	Object obj;
};

// camera_path_play (d026): the current or last path. state is idle, playing,
// finished or aborted; t_s is the client frame time the path has run, at most
// duration_s, the t of its last key; path_id is the label play was given.
class MCPCameraPathState
{
	string state;
	float t_s;
	float duration_s;
	string path_id;
	// Execution identity belongs to the client, not to the order ids were queued.
	// A successful play echoes the prior path it replaced, even if that path's
	// result has not arrived yet. Other pending plays are not thereby superseded.
	int command_id;
	int replaced_command_id;
};

// hud_set (f427): the in-game HUD's player hide flags read back with
// IsContextFlagActive after the set. visible is true when neither is active.
class MCPHudState
{
	bool visible;
	bool hud_hide;
	bool quickbar_hide;
};

// Read-only gameplay_state snapshot. Simulation is the bridge's own flag.
class MCPGameplayState
{
	bool controls_suppressed;
	bool engine_controls_disabled;
	bool hud_shown;
	bool player_simulation_disabled;
};

// action_use / action_hold (204e): the local hologram of a deploy refused with
// hologram_colliding. checks names those of is_floating, is_colliding_bbox,
// is_clipping_roof, is_base_viable and height_placement_check that refuse it,
// pos is the projection's position, and the hologram floats unless the camera
// ray's hit is farther than min_m and nearer than max_m from the player.
class MCPHologram
{
	ref array<string> checks;
	ref array<float> pos;
	float min_m;
	float max_m;
};

// b951: one object the client's world-target search returned.
class MCPSearchHit
{
	string type;
	float distance;
};

// b951: what action_use's client search saw when it found no target.
class MCPActionSearch
{
	ref array<float> center;
	ref array<float> player_pos;
	float radius;
	int scanned;
	bool truncated;
	ref array<ref MCPSearchHit> nearest;
};

class MCPChatLine
{
	int seq;
	int t_client_ms;
	int channel;
	string sender;
	string text;
	bool visible_hierarchy;
	float alpha;
	float screen_x;
	float screen_y;
	float screen_w;
	float screen_h;
	bool replaced;
	int shown_at_ms;
	// True when RecordLine shortened sender or text to its cap.
	bool cut;
};

class MCPChatDrop
{
	int seq;
	int t_client_ms;
	int channel;
	string sender;
	string text;
	// True when RecordDrop shortened sender or text to its cap.
	bool cut;
	string reason;
};

class MCPChatRead
{
	ref array<ref MCPChatLine> lines;
	ref array<ref MCPChatDrop> dropped;
	int marker;
	bool truncated;
	bool hud_shown;

	void MCPChatRead()
	{
		lines = new array<ref MCPChatLine>();
		dropped = new array<ref MCPChatDrop>();
	}
};

// ui_pause reply (726c): top UIScriptedMenu IDs before and after
// MissionGameplay.Pause() (read immediately on sync branches, or on the next
// tick via MCPJob when Pause() defers m_PauseQueued onto OnUpdate), -1 when
// GetMenu() returns null.
class MCPUiPause
{
	int menu_id_before;
	int menu_id_after;

	void MCPUiPause()
	{
		menu_id_before = -1;
		menu_id_after = -1;
	}
};

// ui_menu_set reply (d4b4): the menu name, its open state before and after,
// the ClassName() of the FindMenu(MENU_MAP) instance ("" when not open) and
// the top menu IDs before and after (-1 when GetMenu() returns null).
class MCPUiMenu
{
	string menu;
	bool open_before;
	bool open_after;
	string class_name;
	int menu_id_before;
	int menu_id_after;

	void MCPUiMenu()
	{
		menu = "";
		class_name = "";
		menu_id_before = -1;
		menu_id_after = -1;
	}
};

// ui_map_set reply (d4b4): the MapWidget scale and centre ([x, z] in world
// metres) read before and after, and the ClassName() of the open menu.
class MCPUiMap
{
	float scale_before;
	float scale_after;
	ref array<float> center_before;
	ref array<float> center_after;
	string class_name;

	void MCPUiMap()
	{
		center_before = new array<float>();
		center_after = new array<float>();
		class_name = "";
	}
};

// dev_free_camera_set reply (beb3): FreeDebugCamera.GetInstance().IsActive()
// before the call and after it, read right after the toggle or on the next
// tick by the read job; also sent with dev_free_camera_not_switched.
class MCPDevFreeCamera
{
	bool active_before;
	bool active_after;
};

// players_los_cone raw row (one living candidate inside an observer's yaw cone).
// JsonSerializer always writes every member; unavailable optional fields travel
// with their *_available flag set to false and are omitted by the Python layer.
// Primitives and float arrays only: no entity reference.
class MCPPlayersLosConeRow
{
	string uid;
	int tick_ms;
	string gap_kind;
	string target_uid;
	ref array<float> observer_head;
	ref array<float> target_head;
	bool observer_head_bone;
	bool target_head_bone;
	float distance_m;
	float yaw_deg;
	float yaw_off_deg;
	float pitch_deg;
	bool pitch_deg_available;
	bool ray_hit;
	ref array<float> hit_pos;
	bool hit_pos_available;
	float hit_distance_m;
	bool hit_distance_m_available;
	float clearance_m;
	bool clearance_m_available;
	string hit_type;
	bool hit_type_available;
	string hit_class;
	bool hit_class_available;

	void MCPPlayersLosConeRow()
	{
		observer_head = new array<float>();
		target_head = new array<float>();
		hit_pos = new array<float>();
	}
};

// players_los_cone per-observer summary. yaw_deg is meaningful only when
// yaw_deg_available is true; the Python layer omits yaw_deg otherwise.
class MCPPlayersLosConeObserver
{
	string uid;
	bool found;
	bool yaw_deg_available;
	float yaw_deg;
	int in_radius;
	int in_cone;
	int rays;
	int rows;
};

// players_los_cone header, per-observer summaries, and raw cone rows.
class MCPPlayersLosConeRead
{
	string schema;
	int tick_ms;
	float radius_m;
	float half_yaw_deg;
	bool pitch_filter_applied;
	int observers_max;
	int rays_per_observer_max;
	int rows_per_observer_max;
	bool truncated;
	ref array<ref MCPPlayersLosConeObserver> observers;
	ref array<ref MCPPlayersLosConeRow> rows;

	void MCPPlayersLosConeRead()
	{
		observers = new array<ref MCPPlayersLosConeObserver>();
		rows = new array<ref MCPPlayersLosConeRow>();
	}
};

// loot_los_cone raw row (one loose world InventoryItem inside an observer's yaw cone).
// JsonSerializer always writes every member; unavailable optional fields travel
// with their *_available flag set to false and are omitted by the Python layer.
// Primitives and float arrays only: no entity reference.
class MCPLootLosConeRow
{
	string uid;
	int tick_ms;
	string gap_kind;
	int net_low;
	int net_high;
	string item_type;
	string item_kind;
	ref array<float> item_pos;
	ref array<float> observer_head;
	bool observer_head_bone;
	float distance_m;
	float yaw_deg;
	float yaw_off_deg;
	float pitch_deg;
	bool pitch_deg_available;
	bool ray_hit;
	ref array<float> hit_pos;
	bool hit_pos_available;
	float hit_distance_m;
	bool hit_distance_m_available;
	float clearance_m;
	bool clearance_m_available;
	string hit_type;
	bool hit_type_available;
	string hit_class;
	bool hit_class_available;

	void MCPLootLosConeRow()
	{
		item_pos = new array<float>();
		observer_head = new array<float>();
		hit_pos = new array<float>();
	}
};

// loot_los_cone per-observer summary. yaw_deg is meaningful only when
// yaw_deg_available is true; the Python layer omits yaw_deg otherwise.
class MCPLootLosConeObserver
{
	string uid;
	bool found;
	bool yaw_deg_available;
	float yaw_deg;
	int scanned;
	int in_radius;
	int in_cone;
	int rays;
	int rows;
};

// loot_los_cone header, per-observer summaries, and raw cone rows.
class MCPLootLosConeRead
{
	string schema;
	int tick_ms;
	float radius_m;
	float half_yaw_deg;
	bool pitch_filter_applied;
	int observers_max;
	int rays_per_observer_max;
	int rows_per_observer_max;
	bool truncated;
	ref array<ref MCPLootLosConeObserver> observers;
	ref array<ref MCPLootLosConeRow> rows;

	void MCPLootLosConeRead()
	{
		observers = new array<ref MCPLootLosConeObserver>();
		rows = new array<ref MCPLootLosConeRow>();
	}
};

class MCPResult
{
	int id;
	bool ok;
	string error;
	ref MCPPlayerState state;
	ref array<ref MCPAllPlayer> players;
	ref MCPRaycastHit raycast;
	ref MCPTelemetry telemetry;
	ref MCPCamera camera;
	ref MCPApplied applied;
	ref MCPGetInCondition get_in;
	ref MCPVehicleTraceRead trace;
	string type;
	ref array<float> pos_real;
	bool found;
	bool seated;
	string seat;
	bool sent;
	bool vehicle_fixture_ready;
	bool engine_on_server;
	float speedo_max;
	float pos_delta;
	int gear;
	bool lights_on_client;
	int net_strategy;
	bool is_owner;
	string owner_identity;
	int net_id_low;
	int net_id_high;
	bool is_authority_owner;
	int object_id;
	// object_delete, and loadout_clear: how many objects it deleted.
	int deleted;
	// loadout_clear: the PlayerIdentity.GetPlainId() of the player it
	// cleared, whom the loadout_apply tool then targets by uid; "" for a
	// survivor named by object_id.
	string uid;
	int tick_poll_sent;
	int tick_poll_callback;
	int tick_dispatch;
	// 550: query_all_players answers operator presence, the server's own
	// clock and this session's id in ONE result. server_time_ms is
	// GetGame().GetTime() read in that dispatch (ms since the engine
	// started, not the Python clock). server_id is 1..int.MAX-1, drawn once
	// per script load and constant for the life of the server; no player
	// identity, uid or name enters it. Unassigned on other commands, whose
	// results the daemon prunes both keys from (result_prune.py), so their
	// default 0 is never an answer there.
	int server_time_ms;
	int server_id;
	// F3.1 surface_query — y is SurfaceGetType's return (surface hit Y + out type).
	float y;
	ref array<float> normal;
	// F3.4 object_anim phase after read or write.
	float phase;
	string source;
	// F3.5 inventory_give / b256 inventory_attach item identity.
	string classname;
	ref MCPInventoryAttachReceipt inventory_attach;
	// F3.5: true when dest=hands and hands were occupied — vanilla drops the held
	// item and CallLater-spawns ~500 ms later (SpawnEntityInPlayerInventory returns null).
	bool deferred;
	// inventory_give (71c9): the created item is a Weapon_Base with no running
	// state machine (CanProcessWeaponEvents false, weapon_base.c:270), such as a bow.
	bool weapon_without_fsm;
	// F3.6 object_inspect
	ref MCPObjectInspect inspect;
	// object_set_health read-back, also on health_not_applied and target_gone.
	ref MCPObjectHealth object_health;
	// entities_query: raw nearby objects, nearest-first, cut at args.limit.
	int count_total;
	ref array<ref MCPEntityHit> entities;
	// Client UI verbs (ui_tree / ui_set_text / ui_click).
	ref MCPUiSnapshot ui;
	ref MCPUiRequestEcho ui_request;
	bool clicked;
	string handler;
	int user_id;
	// key_press: delivered means Mission.OnKeyPress was invoked, not consumed.
	bool delivered;
	int dik;
	// player_respawn: the vanilla request sequence ran; completion is asynchronous.
	bool requested;
	// action_use: started means local dispatch only; server ack is not awaited.
	string action;
	string target;
	float distance;
	bool started;
	// action_use (204e): whether the local player is placing once the call
	// ran, which after ActionTogglePlaceObject says which way it went.
	// Unassigned on its refusals before the start and on other commands.
	bool placing;
	// action_use / action_hold (204e): the hologram of a deploy refused with
	// hologram_colliding. Unassigned otherwise.
	ref MCPHologram hologram;
	// action_use / action_hold (b951): what the client's world-target search
	// saw on target_not_found. Unassigned otherwise.
	ref MCPActionSearch target_search;
	// action_use_door / action_use_component. Same default-0 rule as
	// MCPArgs.door_index: 0 is a valid door and a valid component, so
	// the command name, not these fields, is what turns the mode on.
	// door_index is filled only by action_use_door. component_index is
	// filled by action_use_door and action_use_component.
	int door_index;
	int component_index;
	// ui_dialog nested payload. Unassigned on other commands.
	ref MCPDialogResult dialog;
	// hands_take: accepted means the request passed server checks. confirmed
	// stays false; the predictive take finishes later. weapon_state is the read.
	bool accepted;
	bool confirmed;
	ref MCPWeaponState weapon_state;
	// weapon_load (#547): magazine_created is true when this call attached the
	// magazine; a retry attaches none and only sets its count. chambered is
	// true when the current muzzle holds a round once it ran. Both false are
	// answers on weapon_load, and the unassigned default on every other
	// command.
	bool magazine_created;
	bool chambered;
	// input_describe. Unassigned on other commands.
	ref MCPInputDescribe input_describe;
	// object_doors. Unassigned on other commands.
	ref MCPBuildingDoors building_doors;
	// weapon_raise / weapon_aim / weapon_fire / weapon_sights read-back.
	// Unassigned on other commands.
	ref MCPWeaponAction weapon_action;
	// anim_timeline header and paged samples. Unassigned on other commands.
	ref MCPAnimTimelineRead timeline;
	// vehicle_door read-back, also on door_missing. Unassigned on other commands.
	ref MCPVehicleDoor vehicle_door;
	// world_spawn lifetime read-back. Unassigned unless the command carried lifetime_s.
	ref MCPSpawnLifetime lifetime;
	// input_trigger reply, also on its refusals. Unassigned on other commands.
	ref MCPInputTrigger input_trigger;
	// world_time_get read. Unassigned on other commands.
	ref MCPWorldTime world_time;
	// ui_click mode="complete" read-back. Unassigned in direct mode and on other commands.
	ref MCPUiClickSequence click_sequence;
	// player_kill reply. Unassigned on its refusals and on other commands.
	ref MCPPlayerKill player_kill;
	// players_kinematics header and paged rows. Unassigned on other commands.
	ref MCPPlayersKinematicsRead players_kinematics;
	// players_los_cone header, observer summaries, and raw cone rows. Unassigned on other commands.
	ref MCPPlayersLosConeRead players_los_cone;
	// loot_los_cone header, observer summaries, and raw cone rows. Unassigned on other commands.
	ref MCPLootLosConeRead loot_los_cone;
	// bot_start / bot_stop reply. Unassigned on their refusals and on other commands.
	ref MCPBotReport bot;
	// player_set_stance reply. Unassigned on its refusals and on other commands.
	ref MCPPlayerSetStance player_set_stance;
	// player_heal reply. Unassigned on its refusals and on other commands.
	ref MCPPlayerHeal player_heal;
	// player_godmode reply. Unassigned on its refusals and on other commands.
	ref MCPPlayerGodmode player_godmode;
	// player_move reply, also on its refusals once the phase is known.
	// Unassigned on other commands.
	ref MCPPlayerMove player_move;
	// player_trace header and paged samples. Unassigned on other commands.
	ref MCPPlayerTraceRead player_trace;
	// vehicle_telemetry heading. GetDirection of the transport read, the seated
	// one or the nearest to pos (object.c:320): [x, y, z], the same vector
	// vehicle_trace stores as direction_x/y/z. Unassigned when none is read.
	ref array<float> direction;
	// action_cursor snapshot. Unassigned on other commands.
	ref MCPActionCursor action_cursor;
	// player_look_at report. Unassigned on other commands.
	ref MCPLookAt look_at;
	// action_cursor_ids registry ids. Unassigned on other commands.
	ref MCPCursorIds cursor_ids;
	// loadout_get / loadout_apply reply. Unassigned on their refusals and on
	// other commands.
	ref MCPLoadout loadout;
	// action_hold observation. Unassigned on other commands.
	int hold_protocol;
	string hold_id;
	string end_state;
	// Also actor_emote's: the check that refused a new emote (36fa).
	string reason;
	int action_state;
	bool action_state_known;
	float duration_s;
	int completed_cycles;
	string cycles_scope;
	bool placed_known;
	bool already_placed;
	bool flag_restored;
	// Also loadout_clear's: true when every object it deleted read null at
	// its job's last check, which can come one tick after the deadline.
	bool cleanup_complete;
	// action_hold_cancel, and survivor_drive_release (c801): whether the id
	// named the live hold, or the survivor's live drive.
	bool matched;
	// player_view_set read-back after its settle: person_view is third when
	// IsInThirdPerson, else first; camera_class is the ClassName of the
	// player's GetCurrentCamera, empty when it returns null. Unassigned on its
	// refusals and on other commands.
	string person_view;
	string camera_class;
	ref MCPInventoryMove inventory_move;
	// server_perf reply. Only server_perf writes the three scalars; counts is
	// unassigned on other commands.
	float avg_fps;
	int min_fps;
	bool insufficient_samples;
	ref MCPServerPerfCounts counts;
	// nav_path_query reply: FindPath's waypoints flattened as x0, y0, z0,
	// x1, ... (the tool regroups them in threes), their 3D length, and the
	// ends SampleNavmeshPosition snapped. Unassigned on its refusals and on
	// other commands.
	ref array<float> points;
	float length_m;
	ref array<float> from_snapped;
	ref array<float> to_snapped;
	// players_visibility rows. Unassigned on other commands.
	ref array<ref MCPPlayerVisibility> players_visibility;
	// world_spawn_batch reply. Unassigned on its refusals and on other commands.
	ref MCPSpawnBatch world_spawn_batch;
	// scene_entities rows, [] for a scene nothing was registered under.
	// Unassigned on its refusals and on other commands.
	ref array<ref MCPSceneEntity> scene_entities;
	// scene_clear counts, or on scene_shared the pair that blocked it.
	// Unassigned on its other refusals and on other commands.
	ref MCPSceneClear scene_clear;
	// actor_emote: finished, started, timed_out or rejected, and the client
	// GetTickTime seconds from the request to the start and to the end its job
	// saw. A time not reached stays 0 here and the tool drops it. Unassigned on
	// other commands.
	string emote_state;
	float started_after_s;
	float finished_after_s;
	// actor_emote's emote_rejected from a new emote's three checks (36fa):
	// reason names the check, and stance is the local player's then. ""
	// otherwise, and unassigned on other commands.
	string stance;
	// camera_path_play state (d026). Unassigned on other commands.
	ref MCPCameraPathState camera_path;
	// hud_set read-back (f427). Unassigned on other commands.
	ref MCPHudState hud;
	ref MCPGameplayState gameplay;
	ref MCPChatRead chat_read;
	// ui_pause read-back, also on pause_not_opened (726c). Unassigned on other commands.
	ref MCPUiPause ui_pause;
	// ui_menu_set read-back, also on its errors (d4b4). Unassigned on other commands.
	ref MCPUiMenu ui_menu;
	// ui_map_set read-back, also on its errors (d4b4). Unassigned on other commands.
	ref MCPUiMap ui_map;
	// lease_close / lease_close_client census (§2.16). Unassigned on other commands.
	ref MCPLeaseCloseCensus lease_close;
	// dev_free_camera_set read-back, also on dev_free_camera_not_switched (beb3).
	// Unassigned on its other refusals and on other commands.
	ref MCPDevFreeCamera dev_free_camera;
};

class MCPJob
{
	int id;
	string kind;
	ref MCPArgs args;
	Object subject;
	Human actor;
	float deadline_s;
	float prep_deadline_s;
	int phase;
	float sample_start_s;
	float sample_s_target;
	bool fixture_attempted;
	bool vehicle_fixture_ready;
	bool engine_on_server;
	float speedo_max;
	float pos_delta;
	int net_strategy;
	bool is_owner;
	string owner_identity;
	int net_id_low;
	int net_id_high;
	bool is_authority_owner;
	bool seat_attempted;
	bool sim_restored;
	vector start_pos;
	string error;
	int tick_poll_sent;
	int tick_poll_callback;
	int tick_dispatch;
	ref MCPDialogResult dialog;
	int generation;
	int sim_seen;
	ref MCPWeaponAction weapon_action;
	// input_trigger click or hold: the reply posted after the release.
	ref MCPInputTrigger input_trigger;
	// player_move hold: the reply posted after the release.
	ref MCPPlayerMove player_move;
	// loadout_clear: the objects it deleted. The engine nulls each reference
	// once its object is gone.
	ref array<EntityAI> loadout_cleared;
	// loadout_clear: the uid its reply carries (MCPResult.uid).
	string loadout_uid;
	Object move_target;
	// inventory_move: where the item was at dispatch (InventoryLocation type,
	// parent and slot), so the confirmation can tell a move from an item
	// that stayed.
	int move_origin_type;
	Object move_origin_parent;
	int move_origin_slot;
	float move_quantity;
	// server_perf: phase 1 once the first tick has set sample_start_s
	// (GetTickTime); sample_s_target is window_s. perf_frames counts the ticks
	// after that one, perf_second is the whole second of the window the last
	// tick ended in and perf_second_frames its ticks so far (second 0 also
	// holds the first tick), perf_whole_seconds the seconds closed inside the
	// window and perf_min_frames the fewest ticks of one, perf_measured_s the
	// elapsed seconds at the last tick.
	int perf_frames;
	int perf_second;
	int perf_second_frames;
	int perf_whole_seconds;
	int perf_min_frames;
	float perf_measured_s;
	// scene_clear: the counts so far and the entries whose delete is read back.
	ref MCPSceneClear scene_clear;
	ref array<ref MCPSceneEntry> scene_pending;
	// #298: server deletion waits for every vehicle occupant, then another tick.
	ref MCPVehicleEject delete_eject;
	ref array<Object> delete_targets;
	// actor_emote: end is the request to end the playing emote; the times are
	// client GetTickTime seconds of the request and of the start and the end
	// the job saw, and wait_s the seconds after the request in which it
	// records what it sees.
	bool emote_end;
	bool emote_started;
	float emote_request_s;
	float emote_started_s;
	float emote_finished_s;
	float wait_s;
	// camera_set_focus: the apply also sets CGame.OverrideDOF (702f).
	bool camera_focus;
	// ui_pause: carries menu_id_before across the job-runner read-back (726c).
	ref MCPUiPause ui_pause;
	// ui_menu_set: carries the reply and the requested state across the
	// read-back (d4b4): an open is read on the next tick, a close on
	// every tick until the map is gone or its 5 s deadline passes.
	ref MCPUiMenu ui_menu;
	bool ui_menu_open;
	// E1: what the close removed after CloseMapMenu, for its log line.
	string ui_menu_removed;
	// ui_map_set: carries the reply and what was requested across the
	// one-tick read-back (d4b4).
	ref MCPUiMap ui_map;
	float ui_map_scale;
	bool ui_map_scale_set;
	ref array<float> ui_map_center;
	bool ui_map_center_set;
	// dev_free_camera_set: carries active_before across the one-tick read job (beb3).
	ref MCPDevFreeCamera dev_free_camera;
};

class MCPSpawnValidation
{
	bool ok;
	string error;
	vector pos;
	int flags;
	int rotation;
};

class MCPCameraValidation
{
	bool ok;
	string error;
	int mode_id;
	vector pos;
	vector orient;
	vector look_at;
	float fov;
};

class MCPRaycastValidation
{
	bool ok;
	string error;
	vector from;
	vector to;
	int intersect_type;
	float radius;
};

class MCPTelemetryValidation
{
	bool ok;
	string error;
	string mode;
	string type;
	string path;
	vector pos;
	float radius;
	int max_lines;
	ref array<string> mod_classes;
	ref array<ref MCPModFieldSpec> mod_fields;
};
