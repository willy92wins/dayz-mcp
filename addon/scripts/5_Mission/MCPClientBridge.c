// Forwarder for the 4_World REST callbacks: the bridge is reached only
// through MCPClientRestSink, and Shutdown disconnects this link.
class MCPClientRestForwarder : MCPClientRestSink
{
	protected MCPClientBridge m_Owner;

	void MCPClientRestForwarder(MCPClientBridge owner)
	{
		m_Owner = owner;
	}

	void Disconnect()
	{
		m_Owner = null;
	}

	override bool IsConnected()
	{
		return m_Owner != null;
	}

	override bool IsPollActive(MCPClientPollCallback cb)
	{
		if (!m_Owner)
		{
			return false;
		}
		return m_Owner.IsActivePollCallback(cb);
	}

	override void SinkReleaseCallback(RestCallback cb)
	{
		if (m_Owner)
		{
			m_Owner.ReleaseCallback(cb);
		}
	}

	override void SinkRecycleResultCallback(MCPClientResultCallback cb)
	{
		if (m_Owner)
		{
			m_Owner.RecycleResultCallback(cb);
		}
	}

	override void SinkOnPollSuccess(string data, int dataSize)
	{
		if (m_Owner)
		{
			m_Owner.OnPollSuccess(data, dataSize);
		}
	}

	override void SinkOnPollError(int errorCode)
	{
		if (m_Owner)
		{
			m_Owner.OnPollError(errorCode);
		}
	}

	override void SinkOnPollTimeout()
	{
		if (m_Owner)
		{
			m_Owner.OnPollTimeout();
		}
	}

	override void SinkOnResultSuccess(string data, int dataSize)
	{
		if (m_Owner)
		{
			m_Owner.OnResultSuccess(data, dataSize);
		}
	}

	override void SinkOnResultError(int errorCode)
	{
		if (m_Owner)
		{
			m_Owner.OnResultError(errorCode);
		}
	}

	override void SinkOnResultTimeout()
	{
		if (m_Owner)
		{
			m_Owner.OnResultTimeout();
		}
	}
};

class MCPClientDialogSink : MCPDialogSink
{
	protected MCPClientBridge m_Owner;

	void MCPClientDialogSink(MCPClientBridge owner)
	{
		m_Owner = owner;
	}

	override void OnDialogResult(MCPDialogResult dialog)
	{
		if (m_Owner)
		{
			m_Owner.AcceptDialogResult(dialog);
		}
	}
};

//! Scratch for the UI resolver: how many widgets under a scope carry a name
//! and the first one seen. The walk stops counting at two, which is all the
//! contract distinguishes (0, 1, more).
class MCPUiNameMatch
{
	int count;
	Widget first;

	void MCPUiNameMatch()
	{
		count = 0;
		first = null;
	}
};

//! input_trigger (e1ae part 2): the one key this bridge holds. The press is
//! delivered at dispatch. The release comes from the phase (click on the next
//! tick, hold once hold_s has passed), from phase=release, from the press TTL,
//! from RestoreGameplay, when the local player changes or dies, and at
//! shutdown: nothing stays pressed without a scheduled release. Maintained
//! from MCPClientBridge.OnTick on the MCPWeaponControl.MaintainFromTick
//! pattern. Entry game is DayZGame.OnKeyPress/OnKeyRelease (dayzgame.c:2804-2918:
//! modifier flags, the keyboard handler, then the mission); it never presses
//! F4, LMENU or RMENU (IsExitComboKey). Entry mission is
//! Mission.OnKeyPress/OnKeyRelease (gameplay.c:709-710), what key_press calls.
//! Only the call is known: the handlers return nothing.
class MCPInputTriggerControl
{
	// Mirrored by loopback.INPUT_TRIGGER_*; tools/tests keep the copies equal.
	// hold_s and the press TTL are refused outside (0, max], not clamped.
	static const int DIK_MAX = 255;
	static const float HOLD_MAX_S = 10.0;
	static const float PRESS_MAX_TTL_S = 30.0;

	// Counts MaintainFromTick calls, one per bridge OnTick. Its own counter,
	// so a new bridge instance cannot move it back under a held press tick.
	static int s_Tick;
	static bool s_Held;
	static int s_Dik;
	static string s_Entry;
	static string s_Edge;
	static int s_PressTick;
	static float s_DueS;
	static PlayerBase s_Player;
	static int s_Gen;
	// The last release, read by the job that waits on it and by not_held.
	static int s_ReleasedGen;
	static int s_ReleasedDik;
	static string s_ReleasedEntry;
	static string s_ReleasedBy;
	static int s_ReleaseTick;
	static bool s_ReleaseDelivered;
	// db03: set only while the MCP delivers a press, so the mission's key log
	// names that key origin=mcp. Every other press comes from the engine.
	static bool s_Injecting;
	static int s_InjectingDik;

	static bool IsHeld()
	{
		return s_Held;
	}

	static bool Holds(string entry, int dik)
	{
		if (!s_Held)
		{
			return false;
		}
		if (s_Entry != entry)
		{
			return false;
		}
		return s_Dik == dik;
	}

	static string HeldEdge()
	{
		if (!s_Held)
		{
			return "";
		}
		return s_Edge;
	}

	// DayZGame.OnKeyPress sets its left Alt flag on KC_LMENU and calls
	// RequestExit for F4 while that flag is set (dayzgame.c:2855-2858,
	// :2876-2881, DEVELOPER builds). The flag is private and a physical Alt
	// sets it too, so entry game never delivers F4, nor an Alt key that would
	// leave the flag set for a physical F4. KC_RMENU is refused as well:
	// vanilla tests the left flag twice (:2877), and a fix there would count it.
	static bool IsExitComboKey(int dik)
	{
		if (dik == KeyCode.KC_F4)
		{
			return true;
		}
		if (dik == KeyCode.KC_LMENU)
		{
			return true;
		}
		if (dik == KeyCode.KC_RMENU)
		{
			return true;
		}
		return false;
	}

	static int Generation()
	{
		return s_Gen;
	}

	static int PressTick()
	{
		return s_PressTick;
	}

	static bool WasReleased(int generation)
	{
		return s_ReleasedGen == generation;
	}

	static bool LastReleaseWas(string entry, int dik)
	{
		if (s_ReleasedGen <= 0)
		{
			return false;
		}
		if (s_ReleasedEntry != entry)
		{
			return false;
		}
		return s_ReleasedDik == dik;
	}

	static string ReleasedBy()
	{
		return s_ReleasedBy;
	}

	static int ReleaseTick()
	{
		return s_ReleaseTick;
	}

	static bool ReleaseDelivered()
	{
		return s_ReleaseDelivered;
	}

	// false when nothing was called: no game, or entry mission without a mission.
	static bool Deliver(string entry, int dik, bool press)
	{
		Mission mission;
		if (!GetGame())
		{
			return false;
		}
		if (entry == "game")
		{
			if (press)
			{
				s_Injecting = true;
				s_InjectingDik = dik;
				GetGame().OnKeyPress(dik);
				s_Injecting = false;
			}
			else
			{
				GetGame().OnKeyRelease(dik);
			}
			return true;
		}
		if (entry != "mission")
		{
			return false;
		}
		mission = GetGame().GetMission();
		if (!mission)
		{
			return false;
		}
		if (press)
		{
			s_Injecting = true;
			s_InjectingDik = dik;
			mission.OnKeyPress(dik);
			s_Injecting = false;
		}
		else
		{
			mission.OnKeyRelease(dik);
		}
		return true;
	}

	// Delivers the press, then arms its release. -1 while a key is held and 0
	// when nothing was delivered; nothing new is held in either case.
	static int Press(string entry, int dik, string edge, float dueS, PlayerBase player)
	{
		if (s_Held)
		{
			return -1;
		}
		if (!Deliver(entry, dik, true))
		{
			return 0;
		}
		s_Gen = s_Gen + 1;
		s_Held = true;
		s_Dik = dik;
		s_Entry = entry;
		s_Edge = edge;
		s_PressTick = s_Tick;
		s_DueS = dueS;
		s_Player = player;
		return s_Gen;
	}

	// Delivers OnKeyRelease on the held key's entry and records why. The held
	// state is cleared first, so a handler that reaches here again finds
	// nothing to release.
	static void ReleaseAll(string why)
	{
		if (!s_Held)
		{
			return;
		}
		s_Held = false;
		s_Player = null;
		s_ReleasedGen = s_Gen;
		s_ReleasedDik = s_Dik;
		s_ReleasedEntry = s_Entry;
		s_ReleasedBy = why;
		s_ReleaseTick = s_Tick;
		s_ReleaseDelivered = false;
		s_ReleaseDelivered = Deliver(s_Entry, s_Dik, false);
	}

	// Returns before any engine call while no key is held. A dead, changed or
	// missing local player releases at once; otherwise the release waits for
	// a later tick than the press.
	static void MaintainFromTick()
	{
		PlayerBase live;
		s_Tick = s_Tick + 1;
		if (!s_Held)
		{
			return;
		}
		live = null;
		if (GetGame())
		{
			live = PlayerBase.Cast(GetGame().GetPlayer());
		}
		if (!live)
		{
			ReleaseAll("player_changed");
			return;
		}
		if (live != s_Player)
		{
			ReleaseAll("player_changed");
			return;
		}
		if (!live.IsAlive())
		{
			ReleaseAll("player_changed");
			return;
		}
		if (s_Tick <= s_PressTick)
		{
			return;
		}
		if (s_Edge == "click")
		{
			ReleaseAll("phase");
			return;
		}
		if (GetGame().GetTickTime() < s_DueS)
		{
			return;
		}
		if (s_Edge == "hold")
		{
			ReleaseAll("phase");
			return;
		}
		ReleaseAll("ttl");
	}
};

class MCPClientBridge extends MCPJobRunnerOwner
{
	protected const int MAX_DISPATCH_PER_TICK = 4;
	protected const int MAX_PENDING = 16;
	protected const int PENDING_POLL_THRESHOLD = 8;
	protected const int MAX_CALLBACK_REFS = 128;
	// Reserve the daemon ingress cap (loopback.py MAX_QUEUE) per poll, as the
	// server does: a QueuePendingOrFail refusal POSTs too.
	protected const int MAX_POLL_RESULTS = 64;
	protected const float CAMERA_JOB_TIMEOUT_S = 5.0;
	protected const float CAMERA_SETTLE_STEP_S = 0.05;
	protected const int CAMERA_DEFAULT_SETTLE_TICKS = 3;
	// 0 keeps CAMERA_DEFAULT_SETTLE_TICKS. 600 is 30 s of settle.
	protected const int CAMERA_SETTLE_TICKS_MAX = 600;
	protected const int CAMERA_MODE_ORIENT = 1;
	protected const int CAMERA_MODE_LOOKAT = 2;
	protected const int CAMERA_MODE_MATRIX = 3;
	protected const int CAMERA_MODE_FREE = 4;
	protected const int CAMERA_PHASE_SETTLE = 1;
	protected const int CAMERA_PHASE_REPORT = 2;
	// f47b: OnTick calls a staticcamera release spends on FreeDebugCamera before
	// it leaves that one too (BeginCameraHandoff / FinishCameraHandoff).
	protected const int CAMERA_HANDOFF_TICKS = 10;
	// Seated apply is observed via GetCurrentCameraTransform, not m_ActiveCam.
	// Cabin vs requested pose farther than this is an unmoved-cabin fail.
	protected const float CAMERA_SEATED_POSE_EPS_M = 0.05;
	protected const float DRIVE_CLIENT_TIMEOUT_S = 12.0;
	protected const float DRIVE_CLIENT_PREP_TIMEOUT_S = 5.0;
	protected const float VEHICLE_CONTROL_DEFAULT_TTL_S = 3.0;
	protected const float VEHICLE_CONTROL_MAX_TTL_S = 30.0;
	// One command tick is enough to read an override back. 2s fails closed
	// when CommandHandler never runs, ahead of the tool's own wait.
	protected const float WEAPON_READ_TIMEOUT_S = 2.0;
	protected const float DRIVE_CLIENT_SEARCH_RADIUS = 4.0;
	protected const int DRIVE_CLIENT_PHASE_PREP = 0;
	protected const int DRIVE_CLIENT_PHASE_IGNITE = 1;
	protected const int DRIVE_CLIENT_PHASE_REPORT = 4;
	protected const int UI_TREE_DEFAULT_LIMIT = 256;
	protected const int UI_TREE_MAX_LIMIT = 512;
	protected const float ACTION_USE_DEFAULT_RADIUS = 5.0;
	protected const int ACTION_SEARCH_NEAREST_MAX = 8;
	// action_use_door scans view-geometry components for GetDoorIndex == door.
	// A component that is not that door returns -1 (actionopendoors.c:39-45),
	// so the scan cannot stop on -1. Past this cap the result is
	// door_component_not_found. One native call per index, once per command.
	// 2048 covers a door whose only matching component is above 511 (index
	// 876 on the reported building). It is not a component-count API: none
	// was established, and the first match still wins.
	protected const int ACTION_USE_DOOR_COMPONENT_CAP = 2048;
	// input_describe: printable ASCII name, and the selected alternative's keys.
	protected const int INPUT_NAME_MAX = 128;
	protected const int INPUT_KEY_MAX = 16;
	// input_trigger click and hold answer after their release. Past it by this
	// much, the job releases the key itself and answers aborted. The tool waits
	// hold_s plus the same 5 s for a hold.
	protected const float INPUT_TRIGGER_JOB_SLACK_S = 5.0;
	// A player_move hold answers after its release. Past hold_s by this much,
	// the job releases the move itself and answers aborted. The tool waits
	// hold_s plus the same 5 s.
	protected const float PLAYER_MOVE_JOB_SLACK_S = 5.0;
	// actor_emote's wait_s, the seconds its job watches m_bEmoteIsPlaying. Mirrored
	// by ACTOR_EMOTE_WAIT_MIN_S and ACTOR_EMOTE_WAIT_MAX_S in loopback.py; a value
	// outside is refused, never clamped.
	protected const float ACTOR_EMOTE_WAIT_MIN_S = 0.5;
	protected const float ACTOR_EMOTE_WAIT_MAX_S = 30.0;
	// client_perf window_s bounds and job timeout slack in seconds. Mirrors
	// SERVER_PERF_WINDOW_MIN_S / _MAX_S in server.py and loopback.py.
	protected const float CLIENT_PERF_WINDOW_MIN_S = 1.0;
	protected const float CLIENT_PERF_WINDOW_MAX_S = 60.0;
	protected const float CLIENT_PERF_JOB_SLACK_S = 5.0;
	//! Capability census of Dispatch(): the exact set of command.cmd branches
	//! Dispatch() handles before falling to unknown_command, sorted bytewise
	//! and comma-separated. tools/tests/test_bridge_client_capabilities.py
	//! cross-checks it against the dispatcher chain. It is no longer sent on
	//! the poll: the poll sends the mask constant declared below instead. Written as
	//! short literals joined with +, split at commas
	//! (5_Mission\gui\chat\chatline.c:8): the longest single literal in
	//! vanilla is 237 bytes and this census is longer than that.
	protected const string CLIENT_POLL_CAPS = "action_cursor,action_hold,action_hold_cancel,action_use,action_use_component,action_use_door,action_use_target,actor_emote,anim_timeline,camera_get,camera_path_play,camera_path_release,camera_set," + "camera_set_focus,chat_read,client_perf,dev_free_camera_set,engine_set,gameplay_state,hud_set,input_describe,input_override,input_trigger," + "key_press,lease_close_client,player_look_at,player_look_at_release,player_move,player_respawn,player_respawn_survivor,player_trace," + "player_view_set,restore_gameplay,ui_click,ui_dialog,ui_focus,ui_map_set,ui_menu_set,ui_pause,ui_reload_layout,ui_set_text,ui_tree," + "vehicle_control,vehicle_get_in_client,vehicle_release,vehicle_telemetry,vehicle_trace," + "weapon_aim,weapon_fire,weapon_raise,weapon_sights";
	//! Compact announcement sent on every poll as cm=<epoch>.<hex>: the census
	//! above as a bitmask. Bit order is bridge_readiness.CLIENT_CAPABILITY_BITS
	//! in tools/dayz_mcp/bridge_readiness.py (append only, never reorder);
	//! bit i set means the census name at index i is dispatched. Precomputed:
	//! no runtime code computes it, and the tests tie it bit for bit to
	//! CLIENT_POLL_CAPS and to Dispatch().
	protected const string CLIENT_POLL_CAPS_MASK = "1.7ffffffffffff";

	protected static ref MCPClientBridge m_Instance;

	protected RestContext m_Ctx;
	protected RestContext m_PollCtx;
	protected string m_Url;
	protected string m_Key;
	protected string m_PeerInstance;
	protected string m_PollVersion;
	// Set once from CLIENT_POLL_CAPS_MASK (sent as is, no encoding); key and inst are not cached.
	protected string m_PollCapabilities;
	protected float m_PollHz;
	protected float m_Accum;
	// Seconds since the last unconfigured TryInit. The first attempt does not wait.
	protected float m_InitAccumS;
	// Backoff at which a poll failure stops looking transient and the credential on
	// disk is re-read.
	protected const float KEY_RELOAD_BACKOFF_S = 4.0;
	// Unconfigured TryInit period. A queued CallLater would outlive ShutdownInstance.
	protected const float INIT_RETRY_S = 1.0;
	protected const float POLL_WATCHDOG_S = 30.0;
	protected float m_Backoff;
	protected int m_Tick;
	protected int m_ActionHoldCommandId;
	protected int m_TickPollSent;
	protected int m_TickPollCallback;
	protected bool m_PollInFlight;
	protected float m_PollInFlightS;
	// Empty poll that stayed in flight long enough for the daemon to have held it.
	protected bool m_RepollNow;
	protected bool m_Configured;
	protected bool m_InitFailureLogged;
	// Same load counters as MCPBridge (A1). ia counts real TryInit attempts,
	// not frames (A2). The client poll carries them too.
	// Saturate at the same cap: a wrapped negative drops the whole triple.
	protected const int LOAD_COUNTER_CAP = 2000000000;
	// TickCount reports 100 ns CPU ticks: 10,000 ticks per millisecond.
	protected const int TICKS_PER_MS = 10000;
	protected int m_InitAttempts;
	protected int m_Polls;
	protected int m_Cmds;
	protected int m_CmdBytes;
	protected int m_BusyMs;
	protected int m_BusyTicksRemainder;
	protected int m_LastCmdsPerPoll;
	protected float m_LastPollIntervalS;
	protected float m_SincePollS;
	protected bool m_Shutdown;
	protected bool m_ShutdownReentryLogged;
	protected bool m_RestoreNoGameLogged;
	protected bool m_ControlsSuppressed;
	protected bool m_PlayerSimulationDisabled;
	protected bool m_ActiveCamOwned;
	protected Camera m_ActiveCam;
	//! f47b release handoff: the staticcamera it deactivated (deleted when the
	//! handoff finishes; not ref, an entity the world owns) and its OnTick count.
	protected Camera m_CameraHandoffCam;
	protected bool m_CameraHandoffPending;
	protected int m_CameraHandoffTicks;
	//! 702f: true while camera_set_focus has CGame.OverrideDOF enabled.
	protected bool m_CameraDOFActive;
	//! camera_path_play (d026): the current or last path, idle until the first
	//! play, and the staticcamera a playing path moves (not ref, an entity the
	//! world owns; m_ActiveCam holds it as an owned camera).
	protected ref MCPCameraPath m_CameraPath;
	protected Camera m_CameraPathCam;
	//! The command id of the play that started m_CameraPath, the one
	//! camera_path_release must name to stop it; 0 before the first play.
	protected int m_CameraPathCommandId;
	//! m_Tick when that play turned the path's camera on (TickCameraPath).
	protected int m_CameraPathPlayTick;
	protected ref MCPClientRestForwarder m_RestSink;
	protected ref array<ref RestCallback> m_CallbackRefs;
	protected ref array<ref RestCallback> m_PollCallbackRefs;
	protected ref MCPClientPollCallback m_PollCallback;
	protected ref array<ref MCPClientResultCallback> m_ResultCallbackPool;
	protected ref array<ref MCPCommand> m_Pending;
	protected ref MCPJobRunner m_JobRunner;
	// §4 #266: actor_emote started an emote that may outlive its job; the
	// lease close stops and censuses only an emote this flag marks.
	protected bool m_MCPEmoteStarted;
	protected ref array<Object> m_ReadyObjects;
	protected ref array<CargoBase> m_ReadyProxyCargos;
	protected ref MCPDialogController m_Dialog;
	protected ref MCPDialogSink m_DialogSink;
	protected MCPJob m_DialogJob;
	protected bool m_DialogHostTried;
	//! ContinueStartPauseMenu (inbox 5880/1d31): it has closed the start pause
	//! menu or its window has passed, and the job runner's time of the first
	//! call that saw the local player, which opens the window (-1: not yet).
	protected bool m_StartPauseDone;
	protected float m_StartPauseFromS;
	protected const float START_PAUSE_WINDOW_S = 60.0;
	//! §2.6 C14 (PX3 a, PX6 a): ui_pause left a queued pause (vanilla
	//! m_PauseQueued) that was not queued before its call, or opened this
	//! pause menu (MENU_INGAME). Not ref: the UI manager owns the menu. The
	//! mark is the instance, so a pause menu the person opens after MCP's
	//! closed is another menu, not MCP's. MaintainMCPPause keeps each mark as
	//! long as the pause it names; the lease close cancels the queued one
	//! and closes MCP's menu (StopLeaseClosePause), and its census counts both.
	protected bool m_MCPPauseQueued;
	protected UIScriptedMenu m_MCPPauseMenu;
	//! Hot-UI preview root. Not ref: the workspace owns the widget tree; this
	//! pointer only exists so the next reload can Unlink the previous one.
	protected Widget m_UiPreviewRoot;

	void MCPClientBridge()
	{
		m_PollHz = 5.0;
		m_Accum = 0.0;
		m_InitAccumS = 0.0;
		m_Backoff = 0.0;
		m_Tick = 0;
		m_ActionHoldCommandId = -1;
		m_TickPollSent = 0;
		m_TickPollCallback = 0;
		m_PollVersion = "";
		m_PollCapabilities = CLIENT_POLL_CAPS_MASK;
		m_PeerInstance = "";
		m_PollInFlight = false;
		m_PollInFlightS = 0.0;
		m_RepollNow = false;
		m_Configured = false;
		m_InitFailureLogged = false;
		m_InitAttempts = 0;
		m_Polls = 0;
		m_Cmds = 0;
		m_CmdBytes = 0;
		m_BusyMs = 0;
		m_BusyTicksRemainder = 0;
		m_LastCmdsPerPoll = 0;
		m_LastPollIntervalS = 0.0;
		m_SincePollS = 0.0;
		m_Shutdown = false;
		m_ShutdownReentryLogged = false;
		m_RestoreNoGameLogged = false;
		m_ControlsSuppressed = false;
		m_PlayerSimulationDisabled = false;
		m_ActiveCamOwned = false;
		m_CameraHandoffPending = false;
		m_CameraHandoffTicks = 0;
		m_CameraDOFActive = false;
		m_CameraPath = new MCPCameraPath();
		m_CameraPathCommandId = 0;
		m_CameraPathPlayTick = 0;
		m_RestSink = new MCPClientRestForwarder(this);
		m_CallbackRefs = new array<ref RestCallback>();
		m_PollCallbackRefs = new array<ref RestCallback>();
		m_ResultCallbackPool = new array<ref MCPClientResultCallback>();
		m_Pending = new array<ref MCPCommand>();
		m_JobRunner = new MCPJobRunner();
		m_ReadyObjects = new array<Object>();
		m_ReadyProxyCargos = new array<CargoBase>();
		m_DialogHostTried = false;
		m_StartPauseDone = false;
		m_StartPauseFromS = -1.0;
		m_MCPPauseQueued = false;
		m_MCPPauseMenu = null;
	}

	void ~MCPClientBridge()
	{
		Shutdown();
	}

	static MCPClientBridge Get()
	{
		if (!m_Instance)
		{
			m_Instance = new MCPClientBridge();
		}

		return m_Instance;
	}

	static void ShutdownInstance()
	{
		if (m_Instance)
		{
			m_Instance.Shutdown();
			m_Instance = null;
		}
	}

	void OnMissionKeyPress(int key)
	{
		// db03: every key the mission gets on a client the MCP drives, with
		// where it came from and whether the game window had the focus.
		if (m_Configured)
		{
			string origin = "engine";
			if (MCPInputTriggerControl.s_Injecting && MCPInputTriggerControl.s_InjectingDik == key)
			{
				origin = "mcp";
			}
			string appActive = "0";
			if (GetGame().IsAppActive())
			{
				appActive = "1";
			}
			Log("key press key=" + key + " origin=" + origin + " app_active=" + appActive);
		}

		if (!m_Dialog)
		{
			return;
		}

		if (!m_Dialog.IsOpen())
		{
			return;
		}

		Log("OnKeyPress key=" + key);
		m_Dialog.TryCancelFromKey(key, m_JobRunner.GetElapsedS());
	}

	void OnTick(float timeslice)
	{
		PlayerBase overrideLive;
		m_Tick = m_Tick + 1;
		m_SincePollS = m_SincePollS + timeslice;
		// Returns before any engine call while no weapon override is armed.
		MCPWeaponControl.MaintainFromTick();
		// Releases the input_trigger key when its phase, its TTL or the local
		// player says so. Before the job runner, so a click or hold answers in
		// the tick of its release. Returns before any engine call while no key is held.
		MCPInputTriggerControl.MaintainFromTick();
		// Releases the input_override actions on the same causes and reads them
		// on the release tick. Before the job runner for the same reason.
		// Returns before any engine call while no action is held. The local
		// player is the one that must stay; a missing game or player releases.
		overrideLive = null;
		if (MCPInputOverrideControl.IsHeld() && GetGame())
		{
			overrideLive = PlayerBase.Cast(GetGame().GetPlayer());
		}
		MCPInputOverrideControl.MaintainFromTick(overrideLive);
		// Ends the player_move when its hold_s or ttl_s, its arrival or the local
		// player says so, and retries a server release the input channel did not
		// take. Before the job runner, so a hold answers in the tick of its
		// release. Returns before any engine call while no move is active.
		MCPPlayerMoveControl.MaintainFromTick(m_Tick);
		// Releases the vehicle deck a player_teleport left the local player
		// linked to (MCP_TeleportRelease.c). Returns before any engine call
		// while no teleport message is being watched.
		MCPTeleportReleaseControl.MaintainFromTick(timeslice);
		// anim_timeline samples here on every frame, never from a job: the edge
		// sample belongs to the frame the action or callback state changed.
		// Returns before any engine call while no timeline is active.
		MCPAnimTimeline.Tick(timeslice);
		// player_trace samples here on every frame too, never from a job, with
		// this bridge tick; its due times are GetTickTime, so it takes no
		// timeslice. Returns before any engine call while no trace is active.
		MCPPlayerTrace.Tick(m_Tick);
		// Ahead of the job runner, so a restore_gameplay job posts in the very
		// tick the camera handoff finishes (f47b). Returns at once when none runs.
		TickCameraHandoff();
		// camera_path_play moves its camera here on every frame, never from a
		// job, by this frame's timeslice. Returns at once while no path plays.
		TickCameraPath(timeslice);
		// §4 #266: the MCP-started mark falls as soon as its emote stops,
		// even after its job ended. Before the job runner.
		MaintainMCPEmoteStarted();
		// §2.6 C14: the ui_pause marks fall as soon as their pause does,
		// even after the job answered. Before the job runner.
		MaintainMCPPause();
		// E1 (d4b4): the map mark falls as soon as its menu does, even
		// when the player closed it. Before the job runner.
		MaintainMCPMapMenu();

		if (m_JobRunner)
		{
			m_JobRunner.Tick(timeslice, this);
		}

		if (!m_Configured)
		{
			m_InitAccumS = m_InitAccumS + timeslice;
			if (m_InitAttempts == 0 || m_InitAccumS >= INIT_RETRY_S)
			{
				m_InitAccumS = 0.0;
				TryInit();
			}
			return;
		}

		// §2.5: the server named this body's connection before the client had
		// the body (a new character, a respawn) and that announcement was lost;
		// the owner asks its own body once for the number (MCPAskConnGen,
		// MCP_PlayerMove.c). After the return above: an unconfigured bridge
		// sends nothing. The same guard as IsClientInGame() below.
		if (GetGame())
		{
			PlayerBase connGenPlayer = PlayerBase.Cast(GetGame().GetPlayer());
			if (connGenPlayer)
			{
				connGenPlayer.MCPAskConnGen();
			}
		}

		if (!m_DialogHostTried && IsClientInGame())
		{
			m_DialogHostTried = true;
			EnsureDialogHost();
		}

		ContinueStartPauseMenu();

		DrainPending();

		if (m_PollInFlight)
		{
			m_PollInFlightS = m_PollInFlightS + timeslice;
			if (m_PollInFlightS >= POLL_WATCHDOG_S)
			{
				int pollRefs = 0;
				if (m_PollCallbackRefs)
				{
					pollRefs = m_PollCallbackRefs.Count();
				}
				Log("client poll watchdog no callback in_flight_s=" + m_PollInFlightS + " poll_refs=" + pollRefs);
				AbandonInFlightPoll();
				OnPollFail("watchdog");
			}
			return;
		}

		if (m_Pending && m_Pending.Count() > PENDING_POLL_THRESHOLD)
		{
			return;
		}

		if (m_RepollNow)
		{
			m_RepollNow = false;
			StartPoll();
			return;
		}

		m_Accum = m_Accum + timeslice;
		float interval = 1.0 / m_PollHz;
		float wait = interval + m_Backoff;
		if (m_Accum < wait)
		{
			return;
		}

		StartPoll();
	}

	protected int NextLoadCounter(int value)
	{
		if (value < 0 || value >= LOAD_COUNTER_CAP)
		{
			return LOAD_COUNTER_CAP;
		}

		return value + 1;
	}

	protected void TryInit()
	{
		m_InitAttempts = NextLoadCounter(m_InitAttempts);
		RestApi api = GetRestApi();
		if (!api)
		{
			api = CreateRestApi();
		}

		if (!api)
		{
			LogInitFailure("RestApi unavailable");
			return;
		}

		MCPConfig cfg = new MCPConfig();
		string path = "$profile:dayz_mcp.json";
		if (!FileExist(path))
		{
			path = "$mission:dayz_mcp.json";
		}

		if (!FileExist(path))
		{
			LogInitFailure("config not found");
			return;
		}

		JsonFileLoader<MCPConfig>.JsonLoadFile(path, cfg);
		if (!cfg.url || cfg.url == "")
		{
			LogInitFailure("config url missing");
			return;
		}

		if (!cfg.key || cfg.key == "")
		{
			LogInitFailure("config key missing");
			return;
		}

		if (!IsLoopbackBridgeUrl(cfg.url))
		{
			LogInitFailure("config url not loopback");
			return;
		}

		m_Url = cfg.url;
		m_Key = cfg.key;
		m_PeerInstance = "";
		if (cfg.instance != "")
		{
			m_PeerInstance = cfg.instance;
		}
		if (cfg.pollHz > 0.0)
		{
			m_PollHz = cfg.pollHz;
			if (m_PollHz > 60.0)
			{
				m_PollHz = 60.0;
			}
		}

		m_Ctx = api.GetRestContext(m_Url);
		m_PollCtx = api.GetRestContext(PollContextUrl(m_Url));
		if (!m_Ctx || !m_PollCtx)
		{
			LogInitFailure("RestContext unavailable");
			return;
		}

		m_Ctx.SetHeader("application/json");
		m_PollCtx.SetHeader("application/json");
		m_Configured = true;
		m_Backoff = 0.0;
		m_Accum = 0.0;
		Log("client config loaded path=" + path + " url=" + m_Url + " keylen=" + m_Key.Length() + " instlen=" + m_PeerInstance.Length() + " poll_hz=" + m_PollHz);
	}

	protected string LoadCounterQuery()
	{
		int ms = m_LastPollIntervalS * 1000.0;
		if (ms < 0)
		{
			ms = 0;
		}

		return "&ia=" + m_InitAttempts + "&pc=" + m_Polls + "&lpims=" + ms + "&cc=" + m_Cmds + "&cb=" + m_CmdBytes + "&bms=" + m_BusyMs + "&lcp=" + m_LastCmdsPerPoll;
	}

	protected void LogInitFailure(string reason)
	{
		if (m_InitFailureLogged)
		{
			return;
		}

		m_InitFailureLogged = true;
		Log("client init pending: " + reason);
	}

	// Accepted work that still owes a result: POSTs in flight, queued commands and
	// running jobs. The client counted only the queue; the server counts all three.
	protected int OutstandingWork()
	{
		int total = 0;
		if (m_CallbackRefs)
		{
			total = total + m_CallbackRefs.Count();
		}

		if (m_Pending)
		{
			total = total + m_Pending.Count();
		}

		if (m_JobRunner)
		{
			total = total + m_JobRunner.Count();
		}

		return total;
	}

	protected void StartPoll()
	{
		if (!m_PollCtx)
		{
			return;
		}

		// Pause admission only. OnTick ticks jobs and drains pending above the poll
		// decision, so the count keeps falling while polling is held.
		// Leave room for a whole batch and, on top of it, a lease close.
		if (OutstandingWork() > MAX_CALLBACK_REFS - MAX_POLL_RESULTS - 1)
		{
			return;
		}

		m_Accum = 0.0;
		m_PollInFlight = true;
		m_PollInFlightS = 0.0;
		m_TickPollSent = m_Tick;
		if (m_Polls > 0)
		{
			m_LastPollIntervalS = m_SincePollS;
		}
		m_SincePollS = 0.0;
		m_Polls = NextLoadCounter(m_Polls);

		EnsurePollCallback();
		HoldPollCallback();
		string request = "poll?peer=client&key=" + m_Key;
		request = request + "&ver=" + GetPollVersion();
		if (m_PeerInstance != "")
		{
			request = request + "&inst=" + EncodeQueryValue(m_PeerInstance);
		}
		request = request + "&cm=" + m_PollCapabilities;
		request = request + LoadCounterQuery();
		// 800 ms is the daemon poll cap. The script cannot change the 10 s read timeout.
		request = request + "&wait_ms=800";
		m_PollCtx.GET(m_PollCallback, request);
	}

	protected void EnsurePollCallback()
	{
		if (!m_PollCallback)
		{
			m_PollCallback = new MCPClientPollCallback(m_RestSink);
		}
	}

	protected void HoldPollCallback()
	{
		if (!m_PollCallbackRefs || !m_PollCallback)
		{
			return;
		}

		int i = 0;
		while (i < m_PollCallbackRefs.Count())
		{
			if (m_PollCallbackRefs.Get(i) == m_PollCallback)
			{
				return;
			}

			i = i + 1;
		}

		m_PollCallbackRefs.Insert(m_PollCallback);
		MCPClientRestHolder.Hold(m_PollCallback);
	}

	void OnPollSuccess(string data, int dataSize)
	{
		if (!m_Configured)
		{
			return;
		}

		m_TickPollCallback = m_Tick;
		m_PollInFlight = false;

		MCPCommandBatch batch = new MCPCommandBatch();
		JsonSerializer serializer = new JsonSerializer();
		string parseError;
		bool parsed = serializer.ReadFromString(batch, data, parseError);
		if (!parsed)
		{
			Log("client poll parse failed size=" + dataSize + " error=" + parseError);
			OnPollFail("parse_failed");
			return;
		}

		if (!batch.commands)
		{
			Log("client poll returned null commands");
			OnPollFail("null_commands");
			return;
		}

		m_Backoff = 0.0;
		int count = batch.commands.Count();
		if (count > 0)
		{
			m_LastCmdsPerPoll = AddLoadCounter(0, count);
			Log("client poll commands=" + count + " sent_tick=" + m_TickPollSent + " callback_tick=" + m_TickPollCallback);
		}

		// A fast empty keeps 1/pollHz. Only a held empty skips that gap.
		if (count == 0 && m_SincePollS >= 0.4)
		{
			m_RepollNow = true;
		}

		// Defer the new batch when work is already waiting, so it cannot overtake.
		bool deferBehindPending = m_Pending.Count() > 0;
		int i = 0;
		while (i < count)
		{
			MCPCommand command = batch.commands.Get(i);
			if (deferBehindPending)
			{
				QueuePendingOrFail(command);
			}
			else if (i < MAX_DISPATCH_PER_TICK)
			{
				DispatchMeasured(command);
			}
			else
			{
				QueuePendingOrFail(command);
			}
			i = i + 1;
		}
	}

	bool IsActivePollCallback(MCPClientPollCallback cb)
	{
		return cb == m_PollCallback;
	}

	// Poll shares the results RestContext (same URL). GetRestContext caches by
	// exact string, so a distinct poll base is unreachable, and stripping the
	// trailing slash makes the engine concatenate base+request into a malformed
	// URL (error=7). Isolation of stale polls is identity discard of the
	// abandoned callback, not a second context. No reset() is used on this
	// context: a GET or POST can be in flight whenever this runs.
	protected string PollContextUrl(string url)
	{
		return url;
	}

	// No reset(): the abandoned GET is still in flight on the shared context
	// (restapi.c:130-133 clears pending requests). Detach the live pointer so
	// the next StartPoll allocates a new callback; keep the abandoned object
	// in m_PollCallbackRefs and in MCPClientRestHolder until its GET
	// completion drops it. Engine retain of RestCallback passed to GET is
	// unknown, so script-side hold is required either way. An orphan that
	// never completes stays retained (bounded residual leak: one object
	// per abandon).
	protected void AbandonInFlightPoll()
	{
		m_PollCallback = null;
	}

	void OnPollError(int errorCode)
	{
		// OnError may repeat (restapi.c:53); retire this request identity.
		m_PollCallback = null;
		OnPollFail("error=" + errorCode);
	}

	void OnPollTimeout()
	{
		m_PollCallback = null;
		OnPollFail("timeout");
	}

	protected void OnPollFail(string reason)
	{
		if (!m_Configured)
		{
			return;
		}

		m_PollInFlight = false;
		m_PollInFlightS = 0.0;
		m_Accum = 0.0;
		if (m_Backoff <= 0.0)
		{
			m_Backoff = 1.0;
		}
		else
		{
			m_Backoff = m_Backoff * 2.0;
		}

		if (m_Backoff > 30.0)
		{
			m_Backoff = 30.0;
		}

		Log("client poll " + reason + " backoff_s=" + m_Backoff);

		if (m_Backoff >= KEY_RELOAD_BACKOFF_S)
		{
			ReloadKeyAfterFailure();
		}
	}

	// The key is read once at configure time and never again, so rotating
	// it -- or a port reclaim handing the socket to a differently keyed holder --
	// leaves the bridge polling with a dead credential until the mission restarts.
	// The only visible symptom was the backoff above climbing to its 30 s cap.
	// The trigger is persistent failure, not a classified auth error, because the
	// callback receives an ERestResultState and EREST_ERROR shares its value with
	// EREST_ERROR_CLIENTERROR (restapi.c:16-17): a 401 and a refused connection are
	// indistinguishable here. Gated on the backoff so the file read costs at most
	// one per failed poll and never runs on the success path.
	// A changed url is deliberately NOT adopted: that needs a fresh RestContext,
	// which is init territory, not the poll failure path.
	protected void ReloadKeyAfterFailure()
	{
		string path = "$profile:dayz_mcp.json";
		if (!FileExist(path))
		{
			path = "$mission:dayz_mcp.json";
		}

		if (!FileExist(path))
		{
			return;
		}

		MCPConfig cfg = new MCPConfig();
		JsonFileLoader<MCPConfig>.JsonLoadFile(path, cfg);
		if (!cfg.key || cfg.key == "")
		{
			return;
		}

		if (cfg.key == m_Key)
		{
			return;
		}

		m_Key = cfg.key;
		m_Backoff = 0.0;
		Log("client poll key reloaded path=" + path + " keylen=" + m_Key.Length());
	}

	protected void DrainPending()
	{
		if (!m_Pending)
		{
			return;
		}

		int dispatched = 0;
		while (m_Pending.Count() > 0 && dispatched < MAX_DISPATCH_PER_TICK)
		{
			MCPCommand command = m_Pending.Get(0);
			m_Pending.RemoveOrdered(0);
			DispatchMeasured(command);
			dispatched = dispatched + 1;
		}
	}

	protected void QueuePendingOrFail(MCPCommand command)
	{
		if (!command || !m_Pending)
		{
			return;
		}

		// The last slot is kept for a lease close.
		int limit = MAX_PENDING - 1;
		if (command.cmd == "lease_close_client")
		{
			limit = MAX_PENDING;
		}
		if (m_Pending.Count() >= limit)
		{
			PostCommandError(command, "client_bridge_queue_full");
			return;
		}

		m_Pending.Insert(command);
	}

	protected bool IsClientInGame()
	{
		return GetGame() && GetGame().GetPlayer();
	}

	// Inbox 5880/1d31: the client started with the in-game pause menu open in
	// 2 of 3 launches of the 9/11 round (P1b), which ui_click(continuebtn)
	// closed and key_press(dik=1) did not. The reading, not measured: vanilla
	// MissionGameplay queues a pause at its first update when the window is
	// not active, and opens it on a later update once the local player is
	// loaded (1.30 missiongameplay.c:294-299, :308-311, :1306-1331).
	// OnTick calls this once the bridge is configured. The window opens on the
	// first call that sees the local player and lasts START_PAUSE_WINDOW_S on
	// the job runner's clock, so a slow load does not use it up. Within it, a
	// pause menu (MENU_INGAME) on top is closed by the mission's Continue(),
	// the call the pause menu's Continue button queues (ingamemenu.c:213-216).
	// It runs once: after it closed one, or once the window has passed, it
	// never runs again in this mission, so a pause menu opened after that stays
	// open. One Log line says what it did: closed, or not open (none on top in
	// the window), with the mission's elapsed_s and the window's from_s.
	protected void ContinueStartPauseMenu()
	{
		float elapsedS;
		UIManager ui;
		UIScriptedMenu menu;
		MissionGameplay missionGP;

		if (m_StartPauseDone || !m_JobRunner)
		{
			return;
		}

		elapsedS = m_JobRunner.GetElapsedS();
		if (m_StartPauseFromS < 0.0)
		{
			if (!IsClientInGame())
			{
				return;
			}

			m_StartPauseFromS = elapsedS;
		}

		if (elapsedS - m_StartPauseFromS > START_PAUSE_WINDOW_S)
		{
			m_StartPauseDone = true;
			Log("start pause menu not open elapsed_s=" + elapsedS + " from_s=" + m_StartPauseFromS);
			return;
		}

		if (!GetGame())
		{
			return;
		}

		ui = GetGame().GetUIManager();
		if (!ui)
		{
			return;
		}

		menu = ui.GetMenu();
		if (!menu)
		{
			return;
		}

		if (menu.GetID() != MENU_INGAME)
		{
			return;
		}

		missionGP = MissionGameplay.Cast(GetGame().GetMission());
		if (!missionGP)
		{
			return;
		}

		m_StartPauseDone = true;
		missionGP.Continue();
		Log("start pause menu closed elapsed_s=" + elapsedS + " from_s=" + m_StartPauseFromS);
	}

	protected bool HasExclusiveJob()
	{
		int blocking;
		int weaponJobs;
		int triggerJobs;
		int overrideJobs;
		int moveJobs;
		int emoteJobs;
		int uiMenuJobs;
		int uiMapJobs;
		int freeCameraJobs;
		int perfJobs;
		if (!m_JobRunner)
		{
			return false;
		}

		// weapon_action is a one-tick read-back. It must not refuse camera_set.
		// Nor does an input_trigger click or hold, which waits on a key release,
		// a player_move hold, which waits on its release, or an actor_emote,
		// which only watches m_bEmoteIsPlaying. Nor do the ui_menu_set and
		// ui_map_set read-backs (d4b4), which only re-read the menu and its
		// MapWidget: an open on the next tick, a close on every tick until
		// the map is gone or its 5 s deadline passes, the ui_map_set one on
		// the next tick. Nor does a dev_free_camera_set read, which reads
		// the free camera on the next tick.
		blocking = m_JobRunner.CountExcluding("ui_dialog");
		weaponJobs = m_JobRunner.CountOfKind("weapon_action");
		triggerJobs = m_JobRunner.CountOfKind("input_trigger");
		blocking = blocking - weaponJobs - triggerJobs;
		// An input_override press, hold or click job only waits on its release
		// or its first readings, like an input_trigger job.
		overrideJobs = m_JobRunner.CountOfKind("input_override");
		blocking = blocking - overrideJobs;
		moveJobs = m_JobRunner.CountOfKind("player_move");
		blocking = blocking - moveJobs;
		emoteJobs = m_JobRunner.CountOfKind("actor_emote");
		blocking = blocking - emoteJobs;
		uiMenuJobs = m_JobRunner.CountOfKind("ui_menu");
		blocking = blocking - uiMenuJobs;
		uiMapJobs = m_JobRunner.CountOfKind("ui_map");
		blocking = blocking - uiMapJobs;
		freeCameraJobs = m_JobRunner.CountOfKind("dev_free_camera_set");
		blocking = blocking - freeCameraJobs;
		// client_perf only counts frames via GetTickTime and touches no camera,
		// input or UI state.
		perfJobs = m_JobRunner.CountOfKind("client_perf");
		blocking = blocking - perfJobs;
		return blocking > 0;
	}

	// Saturate BEFORE addition so a large byte/time delta cannot wrap int32.
	protected int AddLoadCounter(int value, int amount)
	{
		if (value < 0 || value >= LOAD_COUNTER_CAP)
		{
			return LOAD_COUNTER_CAP;
		}
		if (amount <= 0)
		{
			return value;
		}
		if (amount >= LOAD_COUNTER_CAP - value)
		{
			return LOAD_COUNTER_CAP;
		}
		return value + amount;
	}

	// Includes dispatch rejection/serialization, but not later asynchronous jobs.
	// Carry sub-ms TickCount time across dispatches into whole busy milliseconds.
	protected void DispatchMeasured(MCPCommand command)
	{
		if (!command)
		{
			return;
		}
		m_Cmds = NextLoadCounter(m_Cmds);
		int startedTicks = TickCount(0);
		Dispatch(command);
		int elapsedTicks = TickCount(startedTicks);
		if (elapsedTicks < 0)
		{
			return;
		}
		// Split before adding: even an int32-max delta cannot overflow the remainder.
		int elapsedMs = elapsedTicks / TICKS_PER_MS;
		m_BusyTicksRemainder = m_BusyTicksRemainder + (elapsedTicks % TICKS_PER_MS);
		elapsedMs = elapsedMs + (m_BusyTicksRemainder / TICKS_PER_MS);
		m_BusyTicksRemainder = m_BusyTicksRemainder % TICKS_PER_MS;
		m_BusyMs = AddLoadCounter(m_BusyMs, elapsedMs);
	}

	protected void Dispatch(MCPCommand command)
	{
		string cmd;
		if (!command)
		{
			return;
		}
		cmd = command.cmd;

		MCPResult result = new MCPResult();
		result.id = command.id;
		result.tick_poll_sent = m_TickPollSent;
		result.tick_poll_callback = m_TickPollCallback;
		result.tick_dispatch = m_Tick;
		bool postNow = true;

		if (cmd == "dev_free_camera_set" && !command.args)
		{
			result.ok = false;
			result.error = "bad_args";
			Log("dev_free_camera_set requested=-1 before=-1 after=-1 ok=0 error=bad_args");
			PostResult(result);
			return;
		}

		// Fail-closed readiness gate: every client command touches the
		// local player/camera/vehicle, which the engine has not built during
		// preload. A stale command delivered before the client is in-game crashed
		// the native camera path; reject the whole class before any handler runs.
		if (!IsClientInGame())
		{
			result.ok = false;
			result.error = "client_not_in_game";
			if (cmd == "ui_pause")
			{
				Log("ui_pause before=-1 after=-1 ok=0 error=client_not_in_game");
			}
			if (cmd == "ui_menu_set")
			{
				Log("ui_menu_set ok=0 error=client_not_in_game");
			}
			if (cmd == "ui_map_set")
			{
				Log("ui_map_set ok=0 error=client_not_in_game");
			}
			if (cmd == "dev_free_camera_set")
			{
				Log("dev_free_camera_set requested=-1 before=-1 after=-1 ok=0 error=client_not_in_game");
			}
			PostResult(result);
			return;
		}

		if (command.cmd == "lease_close_client")
		{
			postNow = DispatchLeaseCloseClient(command, result);
		}
		else if (command.cmd == "camera_set")
		{
			postNow = DispatchCameraSet(command, result);
		}
		else if (command.cmd == "camera_get")
		{
			postNow = DispatchCameraGet(command, result);
		}
		else if (command.cmd == "restore_gameplay")
		{
			// A playing camera_path_play ends aborted where its camera stands:
			// RestoreGameplay leaves the camera, and its path, to the caller (d026).
			StopCameraPath();
			RestoreGameplay();
			ReleaseCamera();
			result.ok = true;
			// While a staticcamera release is still handing off to the free camera,
			// a job posts this reply once it has finished (f47b).
			postNow = !QueueRestoreGameplayJob(command, result);
		}
		else if (command.cmd == "key_press")
		{
			postNow = DispatchKeyPress(command, result);
		}
		else if (command.cmd == "player_respawn")
		{
			postNow = DispatchPlayerRespawn(command, result);
		}
		else if (command.cmd == "player_respawn_survivor")
		{
			postNow = DispatchPlayerRespawn(command, result);
		}
		else if (command.cmd == "vehicle_get_in_client")
		{
			postNow = DispatchVehicleGetInClient(command, result);
		}
		else if (command.cmd == "engine_set")
		{
			postNow = DispatchEngineSet(command, result);
		}
		else if (command.cmd == "vehicle_control")
		{
			postNow = DispatchVehicleControl(command, result);
		}
		else if (command.cmd == "vehicle_telemetry")
		{
			postNow = DispatchVehicleTelemetry(command, result);
		}
		else if (command.cmd == "vehicle_trace")
		{
			postNow = DispatchVehicleTrace(command, result);
		}
		else if (command.cmd == "vehicle_release")
		{
			postNow = DispatchVehicleRelease(command, result);
		}
		else if (command.cmd == "ui_tree")
		{
			postNow = DispatchUiTree(command, result);
		}
		else if (command.cmd == "ui_set_text")
		{
			postNow = DispatchUiSetText(command, result);
		}
		else if (command.cmd == "ui_click")
		{
			postNow = DispatchUiClick(command, result);
		}
		else if (command.cmd == "ui_reload_layout")
		{
			postNow = DispatchUiReloadLayout(command, result);
		}
		else if (command.cmd == "ui_focus")
		{
			postNow = DispatchUiFocus(command, result);
		}
		else if (command.cmd == "action_use")
		{
			postNow = DispatchActionUse(command, result);
		}
		else if (command.cmd == "action_use_door")
		{
			postNow = DispatchActionUse(command, result);
		}
		else if (command.cmd == "action_use_component")
		{
			postNow = DispatchActionUse(command, result);
		}
		else if (command.cmd == "action_use_target")
		{
			postNow = DispatchActionUse(command, result);
		}
		else if (command.cmd == "anim_timeline")
		{
			postNow = DispatchAnimTimeline(command, result);
		}
		else if (command.cmd == "input_describe")
		{
			postNow = DispatchInputDescribe(command, result);
		}
		else if (command.cmd == "input_trigger")
		{
			postNow = DispatchInputTrigger(command, result);
		}
		else if (command.cmd == "input_override")
		{
			postNow = DispatchInputOverride(command, result);
		}
		else if (command.cmd == "weapon_aim")
		{
			postNow = DispatchWeaponAim(command, result);
		}
		else if (command.cmd == "weapon_fire")
		{
			postNow = DispatchWeaponFire(command, result);
		}
		else if (command.cmd == "weapon_raise")
		{
			postNow = DispatchWeaponRaise(command, result);
		}
		else if (command.cmd == "weapon_sights")
		{
			postNow = DispatchWeaponSights(command, result);
		}
		else if (command.cmd == "player_move")
		{
			postNow = DispatchPlayerMove(command, result);
		}
		else if (command.cmd == "player_trace")
		{
			postNow = DispatchPlayerTrace(command, result);
		}
		else if (command.cmd == "action_cursor")
		{
			postNow = DispatchActionCursor(command, result);
		}
		else if (command.cmd == "player_look_at")
		{
			postNow = DispatchPlayerLookAt(command, result);
		}
		else if (command.cmd == "player_look_at_release")
		{
			postNow = DispatchPlayerLookAtRelease(command, result);
		}
		else if (command.cmd == "player_view_set")
		{
			postNow = DispatchPlayerViewSet(command, result);
		}
		else if (command.cmd == "action_hold")
		{
			postNow = DispatchActionHold(command, result);
		}
		else if (command.cmd == "action_hold_cancel")
		{
			postNow = DispatchActionHoldCancel(command, result);
		}
		else if (command.cmd == "actor_emote")
		{
			postNow = DispatchActorEmote(command, result);
		}
		else if (command.cmd == "camera_set_focus")
		{
			postNow = DispatchCameraSet(command, result);
		}
		else if (command.cmd == "camera_path_play")
		{
			postNow = DispatchCameraPathPlay(command, result);
		}
		else if (command.cmd == "camera_path_release")
		{
			postNow = DispatchCameraPathRelease(command, result);
		}
		else if (command.cmd == "hud_set")
		{
			postNow = DispatchHudSet(command, result);
		}
		else if (command.cmd == "gameplay_state")
		{
			postNow = DispatchGameplayState(command, result);
		}
		else if (command.cmd == "chat_read")
		{
			postNow = DispatchChatRead(command, result);
		}
		else if (command.cmd == "client_perf")
		{
			postNow = DispatchClientPerf(command, result);
		}
		else if (command.cmd == "ui_pause")
		{
			postNow = DispatchUiPause(command, result);
		}
		else if (command.cmd == "dev_free_camera_set")
		{
			postNow = DispatchDevFreeCameraSet(command, result);
		}
		else if (command.cmd == "ui_menu_set")
		{
			postNow = DispatchUiMenuSet(command, result);
		}
		else if (command.cmd == "ui_map_set")
		{
			postNow = DispatchUiMapSet(command, result);
		}
		else if (command.cmd == "ui_dialog")
		{
			postNow = DispatchUiDialog(command, result);
		}
		else
		{
			result.ok = false;
			result.error = "unknown_command";
		}

		if (postNow)
		{
			PostResult(result);
		}
	}

	// Printable ASCII (codes 32..126), 1..INPUT_NAME_MAX. Same bound as the ingress.
	protected bool IsPrintableInputName(string value)
	{
		if (value == "")
		{
			return false;
		}

		int length = value.Length();
		if (length > INPUT_NAME_MAX)
		{
			return false;
		}

		int i = 0;
		while (i < length)
		{
			string character = value.Substring(i, 1);
			int code = character.ToAscii();
			if (code < 32 || code > 126)
			{
				return false;
			}

			i = i + 1;
		}

		return true;
	}

	// Read GetInputByName. exists is input.ID() >= 0, the input index
	// (uainput.c:25). In 1.29 an unknown name is a shared placeholder whose
	// index is -1 (ficha 4f50): exists stays false and no bind is read.
	// The probe is still published for that placeholder, so a caller can
	// see why exists is false. SelectAlternative is not called: it would
	// change which bind is active. LocalPress is not called.
	protected bool DispatchInputDescribe(MCPCommand command, MCPResult result)
	{
		if (!command.args || !IsPrintableInputName(command.args.name))
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}

		UAInputAPI api = GetUApi();
		if (!api)
		{
			result.ok = false;
			result.error = "input_api_unavailable";
			return true;
		}

		UAInput input = api.GetInputByName(command.args.name);
		MCPInputDescribe described = new MCPInputDescribe();
		if (!input)
		{
			// Probe stays unassigned. A null GetInputByName is exists false.
			described.exists = false;
			result.input_describe = described;
			result.ok = true;
			return true;
		}

		// Index first. Below 0 is the shared placeholder and must not reach
		// a bind read. The same int is what the probe publishes as input_id.
		int inputId = input.ID();
		if (inputId >= 0)
		{
			int bindingCount = input.BindingCount();
			int keyCount = input.BindKeyCount();
			int conflictCount = input.ConflictCount();
			if (bindingCount < 0 || keyCount < 0 || keyCount > INPUT_KEY_MAX || conflictCount < 0)
			{
				result.ok = false;
				result.error = "input_bind_unreadable";
				return true;
			}

			described.exists = true;
			described.binding_count = bindingCount;
			described.locked = input.IsLocked();
			described.conflict_count = conflictCount;

			int keyIndex = 0;
			while (keyIndex < keyCount)
			{
				MCPInputKey bound = new MCPInputKey();
				bound.index = keyIndex;
				bound.key_code = input.GetBindKey(keyIndex);
				bound.device = input.GetBindDevice(keyIndex);
				described.keys.Insert(bound);
				keyIndex = keyIndex + 1;
			}
		}

		// Probe for every non-null hit, including the placeholder, so a
		// caller can see why exists is false. One active-input array per
		// call. NameHash is stored so GetInputByID and the active-list
		// scan use the same value.
		MCPInputProbe probe = new MCPInputProbe();
		int nameHash = input.NameHash();
		probe.input_id = inputId;
		probe.name_hash = nameHash;
		probe.name_string_hash = command.args.name.Hash();
		probe.by_id_found = false;
		probe.by_id_same_hash = false;
		UAInput byId = api.GetInputByID(inputId);
		if (byId)
		{
			probe.by_id_found = true;
			int byIdHash = byId.NameHash();
			if (byIdHash == nameHash)
			{
				probe.by_id_same_hash = true;
			}
		}
		probe.in_active_inputs = false;
		TIntArray activeIds = new TIntArray();
		api.GetActiveInputs(activeIds);
		int activeIndex = activeIds.Find(inputId);
		if (activeIndex >= 0)
		{
			probe.in_active_inputs = true;
		}
		described.probe = probe;

		result.input_describe = described;
		result.ok = true;
		return true;
	}

	protected bool DispatchKeyPress(MCPCommand command, MCPResult result)
	{
		if (!command.args || command.args.dik < 0)
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}

		if (!GetGame() || !GetGame().GetMission())
		{
			result.ok = false;
			result.error = "no_mission";
			return true;
		}

		int dik = command.args.dik;
		MCPInputTriggerControl.s_Injecting = true;
		MCPInputTriggerControl.s_InjectingDik = dik;
		GetGame().GetMission().OnKeyPress(dik);
		MCPInputTriggerControl.s_Injecting = false;
		result.delivered = true;
		result.dik = dik;
		result.ok = true;
		return true;
	}

	// input_trigger (e1ae part 2). kind key delivers one DIK code to a script
	// key handler and releases it (MCPInputTriggerControl). kind input is not
	// this verb: the tool sends it as input_override (DispatchInputOverride).
	protected bool DispatchInputTrigger(MCPCommand command, MCPResult result)
	{
		MCPArgs args;
		MCPInputTrigger reply;
		if (!m_JobRunner)
		{
			result.ok = false;
			result.error = "client_not_in_game";
			return true;
		}
		// Client only. The Dispatch gate already needs a local player.
		if (GetGame().IsDedicatedServer())
		{
			result.ok = false;
			result.error = "client_not_in_game";
			return true;
		}
		if (!command.args)
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}
		args = command.args;
		if (args.trigger_edge != "click" && args.trigger_edge != "hold" && args.trigger_edge != "press" && args.trigger_edge != "release")
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}
		if (!InputTriggerTimesOk(args))
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}
		reply = new MCPInputTrigger();
		reply.kind = args.trigger_kind;
		reply.phase = args.trigger_edge;
		reply.tick_time_s = GetGame().GetTickTime();
		if (args.trigger_kind == "key")
		{
			return DispatchInputTriggerKey(command, result, reply);
		}
		result.ok = false;
		result.error = "bad_args";
		return true;
	}

	// hold_s with the hold edge and hold_ttl_s with the press edge, finite and
	// in (0, max]. An absent key arrives as 0 and is refused here (fb-8779).
	protected bool InputTriggerTimesOk(MCPArgs args)
	{
		if (args.trigger_edge == "hold")
		{
			if (!IsStrictFinite(args.hold_s))
			{
				return false;
			}
			if (args.hold_s <= 0.0)
			{
				return false;
			}
			if (args.hold_s > MCPInputTriggerControl.HOLD_MAX_S)
			{
				return false;
			}
		}
		if (args.trigger_edge == "press")
		{
			if (!IsStrictFinite(args.hold_ttl_s))
			{
				return false;
			}
			if (args.hold_ttl_s <= 0.0)
			{
				return false;
			}
			if (args.hold_ttl_s > MCPInputTriggerControl.PRESS_MAX_TTL_S)
			{
				return false;
			}
		}
		return true;
	}

	// One key at a time. click and hold answer after their release (a job);
	// press answers at once and stays held until release, its TTL, restore,
	// a player change or death, or shutdown.
	protected bool DispatchInputTriggerKey(MCPCommand command, MCPResult result, MCPInputTrigger reply)
	{
		MCPArgs args;
		UIManager ui;
		PlayerBase player;
		MCPJob job;
		string entry;
		string edge;
		int dik;
		int generation;
		float dueS;
		args = command.args;
		entry = args.trigger_entry;
		edge = args.trigger_edge;
		dik = args.dik;
		if (entry != "game" && entry != "mission")
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}
		if (dik < 0 || dik > MCPInputTriggerControl.DIK_MAX)
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}
		reply.entry = entry;
		reply.dik = dik;
		ui = GetGame().GetUIManager();
		if (ui && ui.GetMenu())
		{
			reply.menu_open = true;
		}
		result.input_trigger = reply;
		// Entry game never presses F4, LMENU or RMENU, whatever this verb or the
		// physical keyboard holds (see IsExitComboKey). Entry mission reaches the
		// mission handlers without DayZGame's flags. A release goes on: none of
		// these keys can be held on entry game. Checked before busy.
		if (entry == "game" && edge != "release" && MCPInputTriggerControl.IsExitComboKey(dik))
		{
			result.ok = false;
			result.error = "would_request_exit";
			return true;
		}
		if (edge == "release")
		{
			return ReleaseInputTriggerKey(result, reply, entry, dik);
		}
		if (MCPInputTriggerControl.IsHeld() || m_JobRunner.CountOfKind("input_trigger") > 0)
		{
			result.ok = false;
			result.error = "input_trigger_busy";
			return true;
		}
		player = PlayerBase.Cast(GetGame().GetPlayer());
		if (!player)
		{
			result.ok = false;
			result.error = "client_not_in_game";
			return true;
		}
		dueS = -1.0;
		if (edge == "hold")
		{
			dueS = reply.tick_time_s + args.hold_s;
		}
		if (edge == "press")
		{
			dueS = reply.tick_time_s + args.hold_ttl_s;
		}
		generation = MCPInputTriggerControl.Press(entry, dik, edge, dueS, player);
		if (generation < 0)
		{
			result.ok = false;
			result.error = "input_trigger_busy";
			return true;
		}
		if (generation == 0)
		{
			result.ok = false;
			result.error = "no_mission";
			return true;
		}
		reply.delivered_press = true;
		reply.press_tick = MCPInputTriggerControl.PressTick();
		reply.release_due_s = dueS;
		if (edge == "press")
		{
			result.ok = true;
			return true;
		}
		job = new MCPJob();
		job.id = command.id;
		job.kind = "input_trigger";
		job.generation = generation;
		job.deadline_s = m_JobRunner.GetElapsedS() + INPUT_TRIGGER_JOB_SLACK_S;
		if (edge == "hold")
		{
			job.deadline_s = job.deadline_s + args.hold_s;
		}
		job.tick_poll_sent = result.tick_poll_sent;
		job.tick_poll_callback = result.tick_poll_callback;
		job.tick_dispatch = result.tick_dispatch;
		job.input_trigger = reply;
		m_JobRunner.AddJob(job);
		return false;
	}

	// release ends a press this verb holds on the same entry and dik. A click
	// or hold owns its release. Anything else is not_held, which carries the
	// last release of that same key when there was one.
	protected bool ReleaseInputTriggerKey(MCPResult result, MCPInputTrigger reply, string entry, int dik)
	{
		string heldEdge;
		heldEdge = MCPInputTriggerControl.HeldEdge();
		if (heldEdge == "press" && MCPInputTriggerControl.Holds(entry, dik))
		{
			MCPInputTriggerControl.ReleaseAll("phase");
			FillInputTriggerRelease(reply);
			result.ok = true;
			return true;
		}
		if (heldEdge == "click" || heldEdge == "hold" || m_JobRunner.CountOfKind("input_trigger") > 0)
		{
			result.ok = false;
			result.error = "input_trigger_busy";
			return true;
		}
		if (MCPInputTriggerControl.LastReleaseWas(entry, dik))
		{
			FillInputTriggerRelease(reply);
		}
		result.ok = false;
		result.error = "not_held";
		return true;
	}

	protected void FillInputTriggerRelease(MCPInputTrigger reply)
	{
		reply.released_by = MCPInputTriggerControl.ReleasedBy();
		reply.release_tick = MCPInputTriggerControl.ReleaseTick();
		reply.delivered_release = MCPInputTriggerControl.ReleaseDelivered();
	}

	// input_override (fb-20261225-120009-4a2a): holds the named UAInput
	// actions at the given values so a mod's inputs.xml action reads them
	// (MCPInputOverrideControl). Every name is resolved before anything is
	// applied; the control applies the whole map or nothing. click, hold and
	// press answer from a job: press once its first readings exist, hold and
	// click after their release. release removes everything this tool holds.
	protected bool DispatchInputOverride(MCPCommand command, MCPResult result)
	{
		MCPArgs args;
		MCPInputTrigger reply;
		PlayerBase player;
		UAInputAPI api;
		UAInput input;
		MCPJob job;
		string edge;
		string refused;
		string name;
		int count;
		int i;
		int resolvedId;
		float dueS;
		array<string> names;
		array<float> values;
		array<int> ids;
		if (!m_JobRunner)
		{
			result.ok = false;
			result.error = "client_not_in_game";
			return true;
		}
		// Client only. The Dispatch gate already needs a local player.
		if (GetGame().IsDedicatedServer())
		{
			result.ok = false;
			result.error = "client_not_in_game";
			return true;
		}
		if (!command.args)
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}
		args = command.args;
		reply = new MCPInputTrigger();
		reply.kind = "input";
		reply.phase = args.trigger_edge;
		reply.tick_time_s = GetGame().GetTickTime();
		result.input_trigger = reply;
		edge = args.trigger_edge;
		if (edge != "click" && edge != "hold" && edge != "press" && edge != "release")
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}
		if (!InputTriggerTimesOk(args))
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}
		if (!MCPInputOverrideControl.Available())
		{
			result.ok = false;
			result.error = "input_override_unavailable";
			return true;
		}
		if (edge == "release")
		{
			return ReleaseInputOverride(result, reply);
		}
		names = args.input_names;
		values = args.input_values;
		if (!names || !values)
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}
		count = names.Count();
		if (count < 1 || values.Count() != count)
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}
		i = 0;
		while (i < count)
		{
			name = names.Get(i);
			if (!IsPrintableInputName(name) || !IsStrictFinite(values.Get(i)))
			{
				result.ok = false;
				result.error = "bad_args";
				return true;
			}
			i = i + 1;
		}
		if (MCPInputOverrideControl.HeldEdge() == "click" || MCPInputOverrideControl.HeldEdge() == "hold" || m_JobRunner.CountOfKind("input_override") > 0)
		{
			result.ok = false;
			result.error = "input_trigger_busy";
			return true;
		}
		api = GetUApi();
		if (!api)
		{
			result.ok = false;
			result.error = "input_api_unavailable";
			return true;
		}
		// Resolve every name before anything is applied: null and ID() < 0
		// (the shared unknown-name placeholder, ficha 4f50) are input_unknown,
		// IsLocked is input_locked. The refused action is named in inputs.
		ids = new array<int>();
		i = 0;
		while (i < count)
		{
			name = names.Get(i);
			input = api.GetInputByName(name);
			if (!input)
			{
				FillInputOverrideRefusal(reply, name, -1, values.Get(i));
				result.ok = false;
				result.error = "input_unknown";
				return true;
			}
			resolvedId = input.ID();
			if (resolvedId < 0)
			{
				FillInputOverrideRefusal(reply, name, resolvedId, values.Get(i));
				result.ok = false;
				result.error = "input_unknown";
				return true;
			}
			if (input.IsLocked())
			{
				FillInputOverrideRefusal(reply, name, resolvedId, values.Get(i));
				result.ok = false;
				result.error = "input_locked";
				return true;
			}
			ids.Insert(resolvedId);
			i = i + 1;
		}
		player = PlayerBase.Cast(GetGame().GetPlayer());
		if (!player)
		{
			result.ok = false;
			result.error = "client_not_in_game";
			return true;
		}
		dueS = -1.0;
		if (edge == "hold")
		{
			dueS = reply.tick_time_s + args.hold_s;
		}
		if (edge == "press")
		{
			dueS = reply.tick_time_s + args.hold_ttl_s;
		}
		refused = MCPInputOverrideControl.Apply(player, edge, dueS, names, values, ids, true);
		if (refused != "")
		{
			i = names.Find(refused);
			if (i >= 0)
			{
				FillInputOverrideRefusal(reply, refused, ids.Get(i), values.Get(i));
			}
			else
			{
				FillInputOverrideRefusal(reply, refused, -1, 0.0);
			}
			result.ok = false;
			result.error = "input_override_refused";
			return true;
		}
		reply.press_tick = MCPInputOverrideControl.PressTick();
		reply.release_due_s = dueS;
		job = new MCPJob();
		job.id = command.id;
		job.kind = "input_override";
		job.generation = MCPInputOverrideControl.Generation();
		job.deadline_s = m_JobRunner.GetElapsedS() + INPUT_TRIGGER_JOB_SLACK_S;
		if (edge == "hold")
		{
			job.deadline_s = job.deadline_s + args.hold_s;
		}
		if (edge == "press")
		{
			job.deadline_s = job.deadline_s + args.hold_ttl_s;
		}
		if (edge == "click")
		{
			// The click ends on a CommandHandler tick; WEAPON_READ_TIMEOUT_S
			// fails closed when CommandHandler never runs (see its comment).
			job.deadline_s = m_JobRunner.GetElapsedS() + WEAPON_READ_TIMEOUT_S;
		}
		job.tick_poll_sent = result.tick_poll_sent;
		job.tick_poll_callback = result.tick_poll_callback;
		job.tick_dispatch = result.tick_dispatch;
		job.input_trigger = reply;
		m_JobRunner.AddJob(job);
		return false;
	}

	// release ends every action this tool holds. A click or hold owns its
	// release, and a press job still waiting for its first readings is busy
	// too. With nothing held it is not_held, which carries the last release
	// when there was one.
	protected bool ReleaseInputOverride(MCPResult result, MCPInputTrigger reply)
	{
		string heldEdge;
		heldEdge = MCPInputOverrideControl.HeldEdge();
		if (heldEdge == "click" || heldEdge == "hold" || m_JobRunner.CountOfKind("input_override") > 0)
		{
			result.ok = false;
			result.error = "input_trigger_busy";
			return true;
		}
		if (heldEdge == "press")
		{
			MCPInputOverrideControl.ReleaseAll("phase");
			FillInputOverrideRelease(reply);
			result.ok = true;
			return true;
		}
		if (MCPInputOverrideControl.HasLastRelease())
		{
			FillInputOverrideRelease(reply);
		}
		result.ok = false;
		result.error = "not_held";
		return true;
	}

	// The one inputs entry of a refusal: the action that failed, resolved when
	// it was, and the value that was asked for it. bridge_errors publishes its
	// name as observed=name=<name>.
	protected void FillInputOverrideRefusal(MCPInputTrigger reply, string name, int inputId, float value)
	{
		MCPInputOverrideReading reading;
		if (!reply)
		{
			return;
		}
		reading = new MCPInputOverrideReading();
		reading.name = name;
		reading.input_id = inputId;
		reading.value = value;
		reply.inputs.Insert(reading);
	}

	protected void FillInputOverrideRelease(MCPInputTrigger reply)
	{
		reply.released_by = MCPInputOverrideControl.ReleasedBy();
		reply.release_tick = MCPInputOverrideControl.ReleaseTick();
	}

	// The readings of this job's generation, taken while the override was
	// still held, into its reply. A reply without readings keeps its empty
	// inputs and window_active false.
	protected void CopyInputOverrideReadings(MCPInputTrigger reply)
	{
		MCPInputOverrideReading reading;
		int i;
		int count;
		if (!reply)
		{
			return;
		}
		reply.inputs = new array<ref MCPInputOverrideReading>();
		count = MCPInputOverrideControl.ReadingsCount();
		i = 0;
		while (i < count)
		{
			reading = MCPInputOverrideControl.ReadingAt(i);
			if (reading)
			{
				reply.inputs.Insert(reading);
			}
			i = i + 1;
		}
		reply.window_active = MCPInputOverrideControl.WindowActive();
	}

	protected bool DispatchPlayerRespawn(MCPCommand command, MCPResult result)
	{
		if (!GetGame())
		{
			result.ok = false;
			result.error = "no_game";
			return true;
		}

		MissionGameplay missionGP = MissionGameplay.Cast(GetGame().GetMission());
		if (!missionGP)
		{
			result.ok = false;
			result.error = "no_mission";
			return true;
		}

		bool pinned = command.cmd == "player_respawn_survivor";
		if (pinned)
		{
			if (!command.args || command.args.survivor_type == "")
			{
				result.ok = false;
				result.error = "bad_args";
				return true;
			}
			array<string> available = GetGame().ListAvailableCharacters();
			if (!available || available.Find(command.args.survivor_type) < 0)
			{
				result.ok = false;
				result.error = "survivor_type_unavailable";
				return true;
			}
			if (missionGP.GetRespawnModeClient() != GameConstants.RESPAWN_MODE_CUSTOM)
			{
				result.ok = false;
				result.error = "respawn_mode_random";
				return true;
			}
		}

		// Vanilla respawns only a dead, unconscious or restrained player:
		// MissionServer.OnClientRespawnEvent kills an unconscious or
		// restrained one and leaves any other living one alone
		// (missionserver.c:611-624), and InGameMenu offers the respawn only
		// to a dead or unconscious one (ingamemenu.c:321-326). On a living,
		// conscious, free player the request would change nothing on the
		// server while the recipe below still ran SimulateDeath and the
		// death screen here. Refused after the argument checks, before
		// anything changes. A null player never gets here (Dispatch answers
		// client_not_in_game first); the null test only keeps the read safe.
		// The recipe keeps its own read after RespawnPlayer, as vanilla does.
		PlayerBase localPlayer = PlayerBase.Cast(GetGame().GetPlayer());
		if (localPlayer && localPlayer.IsAlive() && !localPlayer.IsUnconscious() && !localPlayer.IsRestrained())
		{
			result.ok = false;
			result.error = "player_alive_conscious";
			return true;
		}

		UIScriptedMenu respawnMenu;
		UIManager ui = GetGame().GetUIManager();
		if (ui)
		{
			respawnMenu = ui.GetMenu();
		}

		// Mirror vanilla InGameMenu.GameRespawn (5_Mission/gui/ingamemenu.c).
		if (pinned)
		{
			MenuDefaultCharacterData charData = GetGame().GetMenuDefaultCharacterData(false);
			charData.SetCharacterType(command.args.survivor_type);
			charData.SetRandomCharacterForced(false);
		}
		else
		{
			GetGame().GetMenuDefaultCharacterData(false).SetRandomCharacterForced(true);
		}
		GetGame().RespawnPlayer();

		PlayerBase player = PlayerBase.Cast(GetGame().GetPlayer());
		if (player)
		{
			player.SimulateDeath(true);
			GetGame().GetCallQueue(CALL_CATEGORY_GUI).Call(player.ShowDeadScreen, true, 0);
		}

		missionGP.DestroyAllMenus();
		missionGP.SetPlayerRespawning(true);
		missionGP.Continue();
		if (respawnMenu)
		{
			respawnMenu.Close();
		}

		result.requested = true;
		result.ok = true;
		return true;
	}

	protected bool DispatchCameraSet(MCPCommand command, MCPResult result)
	{
		MCPCameraValidation validation = ValidateCameraArgs(command.args);
		if (!validation.ok)
		{
			result.ok = false;
			result.error = validation.error;
			return true;
		}

		// camera_set_focus is camera_set plus CGame.OverrideDOF after the camera
		// it applies is active (702f). The command name turns focus on, so
		// camera_set never reads the five focus fields and an older bridge
		// answers unknown_command instead of dropping them.
		bool focus = command.cmd == "camera_set_focus";
		if (focus && !IsValidCameraFocus(command.args))
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}

		if (HasExclusiveJob())
		{
			result.ok = false;
			result.error = "busy";
			return true;
		}

		// The camera is applied here, at dispatch, and the job only settles and
		// reports: no job changes anything (d026). A failed apply hands
		// gameplay back and answers at once with its error.
		MCPJob job = new MCPJob();
		job.id = command.id;
		job.kind = "camera_set";
		job.args = command.args;
		job.camera_focus = focus;
		bool applied = ApplyCameraSet(job);
		if (!applied)
		{
			RestoreGameplay();
			result.ok = false;
			result.error = job.error;
			return true;
		}

		job.phase = CAMERA_PHASE_SETTLE;
		job.sample_s_target = ResolveSettleSeconds(command.args);
		job.sample_start_s = m_JobRunner.GetElapsedS();
		// Settle plus the same five seconds of apply/report slack. A fixed
		// five-second deadline cancelled a 200-tick settle (10 s) unfinished.
		job.deadline_s = m_JobRunner.GetElapsedS() + job.sample_s_target + CAMERA_JOB_TIMEOUT_S;
		job.tick_poll_sent = result.tick_poll_sent;
		job.tick_poll_callback = result.tick_poll_callback;
		job.tick_dispatch = result.tick_dispatch;
		m_JobRunner.AddJob(job);

		Log("client job queued id=" + job.id + " kind=camera_set deadline_s=" + job.deadline_s);
		return false;
	}

	// 702f: focus_distance in metres, finite and above 0, and focus_blur,
	// focus_length, focus_length_near and focus_depth_offset finite and 0 or
	// more, the five DOF values of CGame.OverrideDOF (game.c:1379). NaN fails
	// every comparison, so it is tested first; float.MAX stands for an
	// infinity, as the server's IsFiniteFloat does.
	protected bool IsValidCameraFocus(MCPArgs args)
	{
		float distance;
		float blur;
		float length;
		float lengthNear;
		float depthOffset;
		if (!args)
		{
			return false;
		}

		distance = args.focus_distance;
		blur = args.focus_blur;
		length = args.focus_length;
		lengthNear = args.focus_length_near;
		depthOffset = args.focus_depth_offset;
		if (distance != distance || blur != blur || length != length || lengthNear != lengthNear || depthOffset != depthOffset)
		{
			return false;
		}
		if (distance <= 0.0 || distance >= float.MAX)
		{
			return false;
		}
		if (blur < 0.0 || blur >= float.MAX)
		{
			return false;
		}
		if (length < 0.0 || length >= float.MAX)
		{
			return false;
		}
		if (lengthNear < 0.0 || lengthNear >= float.MAX)
		{
			return false;
		}
		if (depthOffset < 0.0 || depthOffset >= float.MAX)
		{
			return false;
		}
		return true;
	}

	// camera_path_play answers at dispatch: play applies its first key, then TickCameraPath moves it.
	// Refused/busy plays change nothing. state/stop require a matching path_id when given.
	protected bool DispatchCameraPathPlay(MCPCommand command, MCPResult result)
	{
		int replacedCommandId;
		MCPCameraPath candidate;
		Object cameraObject;
		Camera cam;
		FreeDebugCamera freeCam;
		PlayerBase player;
		string error;
		string mode;
		if (!command.args)
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}

		mode = command.args.mode;
		if (mode == "play")
		{
			candidate = new MCPCameraPath();
			error = candidate.Load(command.args);
			if (error != "")
			{
				result.ok = false;
				result.error = error;
				return true;
			}
			if (HasExclusiveJob())
			{
				result.ok = false;
				result.error = "busy";
				return true;
			}

			// The camera is made and checked before anything is torn down, so a
			// play that fails here leaves everything as it was: the camera on
			// screen, the controls, the HUD, the player simulation and the last
			// path's state. Only the object it made, if any, is deleted.
			cameraObject = g_Game.CreateObject("staticcamera", candidate.StartPosition(), true);
			cam = Camera.Cast(cameraObject);
			if (!cam)
			{
				if (cameraObject)
				{
					g_Game.ObjectDelete(cameraObject);
				}
				result.ok = false;
				result.error = "camera_create_failed";
				return true;
			}

			StopCameraPath();
			FinishCameraHandoff();
			SuppressGameplay();
			// After a camera_set free the free camera is still on and the player
			// simulation off (ApplyFreeCamera): both go back as the end of a
			// handoff puts them, so the path's camera is the only one on.
			freeCam = FreeDebugCamera.GetInstance();
			if (freeCam && freeCam.IsActive())
			{
				freeCam.SetActive(false);
			}
			player = PlayerBase.Cast(GetGame().GetPlayer());
			if (player && m_PlayerSimulationDisabled)
			{
				player.DisableSimulation(false);
				m_PlayerSimulationDisabled = false;
			}
			DeleteOwnedCamera();
			ClearCameraDOF("camera_path_play");

			candidate.Begin();
			candidate.Apply(cam);
			cam.SetActive(true);
			m_ActiveCam = cam;
			m_ActiveCamOwned = true;
			m_CameraPath = candidate;
			m_CameraPathCam = cam;
			replacedCommandId = m_CameraPathCommandId;
			m_CameraPathCommandId = command.id;
			m_CameraPathPlayTick = m_Tick;
			Log("camera path playing id=" + command.id + " path_id=" + command.args.path_id + " duration_s=" + candidate.Duration());

			result.camera_path = new MCPCameraPathState();
			m_CameraPath.Fill(result.camera_path);
			result.camera_path.command_id = m_CameraPathCommandId;
			result.camera_path.replaced_command_id = replacedCommandId;
			result.ok = true;
			return true;
		}

		if (mode != "state" && mode != "stop")
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}
		if (!MCPCameraPath.IsValidPathId(command.args.path_id))
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}
		if (command.args.path_id != "" && !m_CameraPath.HasPathId(command.args.path_id))
		{
			result.ok = false;
			result.error = "path_not_found";
			return true;
		}

		if (mode == "stop")
		{
			// The camera keeps the pose of the last frame the path applied.
			StopCameraPath();
		}

		result.camera_path = new MCPCameraPathState();
		m_CameraPath.Fill(result.camera_path);
		result.camera_path.command_id = m_CameraPathCommandId;
		result.ok = true;
		return true;
	}

	// camera_path_release is public. Loopback also sends it when the owning
	// lease ends or a delivered play is abandoned. Unlike mode=stop it releases the
	// camera and restores gameplay. Only the matching playing command_id
	// can be released, so a late release cannot end a later play. The result
	// answers whether it matched.
	protected bool DispatchCameraPathRelease(MCPCommand command, MCPResult result)
	{
		if (!command.args || command.args.command_id <= 0)
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}

		result.matched = false;
		if (m_CameraPath.IsPlaying() && m_CameraPathCommandId == command.args.command_id)
		{
			StopCameraPath();
			m_CameraPathCommandId = 0;
			ReleaseCamera();
			RestoreGameplay();
			result.matched = true;
			result.ok = true;
			// Like restore_gameplay (f47b): while the staticcamera handoff still
			// holds the player simulation off, a job posts this reply once the
			// handoff has finished, so gameplay_state read right after it sees
			// the simulation back on (Sol P2, 263t2).
			return !QueueCameraPathReleaseJob(command, result);
		}
		result.ok = true;
		return true;
	}

	// Same wait as QueueRestoreGameplayJob, for a matched camera_path_release.
	// The posted reply carries matched=true. True when queued.
	protected bool QueueCameraPathReleaseJob(MCPCommand command, MCPResult result)
	{
		if (!m_CameraHandoffPending)
		{
			return false;
		}

		MCPJob job = new MCPJob();
		job.id = command.id;
		job.kind = "camera_path_release";
		job.deadline_s = m_JobRunner.GetElapsedS() + CAMERA_JOB_TIMEOUT_S;
		job.tick_poll_sent = result.tick_poll_sent;
		job.tick_poll_callback = result.tick_poll_callback;
		job.tick_dispatch = result.tick_dispatch;
		m_JobRunner.AddJob(job);

		Log("client job queued id=" + job.id + " kind=camera_path_release deadline_s=" + job.deadline_s);
		return true;
	}

	// hud_set (f427): the in-game HUD's player hide flags, the ones vanilla's
	// UAUIQuickbarToggle key toggles (missiongameplay.c:542-557).
	// ShowHudPlayer and ShowQuickbarPlayer set HUD_HIDE and QUICKBAR_HIDE to
	// !visible (ingamehud.c:897-906). HUD_DISABLE, the options menu's flag, and
	// the Hud.Show that camera_set's SuppressGameplay uses are not touched. The
	// answer reads both flags back (ingamehudvisibility.c:120-126).
	protected bool DispatchHudSet(MCPCommand command, MCPResult result)
	{
		Mission mission;
		IngameHud hud;
		IngameHudVisibility visibility;
		MCPHudState state;
		if (!command.args)
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}

		mission = GetGame().GetMission();
		if (mission)
		{
			hud = IngameHud.Cast(mission.GetHud());
		}
		if (hud)
		{
			visibility = hud.GetHudVisibility();
		}
		if (!visibility)
		{
			result.ok = false;
			result.error = "hud_unavailable";
			return true;
		}

		hud.ShowHudPlayer(command.args.visible);
		hud.ShowQuickbarPlayer(command.args.visible);

		state = new MCPHudState();
		state.hud_hide = visibility.IsContextFlagActive(EHudContextFlags.HUD_HIDE);
		state.quickbar_hide = visibility.IsContextFlagActive(EHudContextFlags.QUICKBAR_HIDE);
		state.visible = !state.hud_hide && !state.quickbar_hide;
		result.hud = state;
		result.ok = true;
		return true;
	}

	// Vanilla missiongameplay.c:1119; ingamehud.c:373,1026;
	// enwidgets.c:138. Read the widget Show changes, not the deprecated
	// IsHudVisible stub. HUD_HIDE/QUICKBAR_HIDE remain separate context flags.
	protected bool DispatchGameplayState(MCPCommand command, MCPResult result)
	{
		MissionGameplay mission = MissionGameplay.Cast(GetGame().GetMission());
		if (!mission)
		{
			result.ok = false;
			result.error = "client_not_in_game";
			return true;
		}
		IngameHud hud = IngameHud.Cast(mission.GetHud());
		IngameHudVisibility visibility;
		Widget panel;
		if (hud)
		{
			visibility = hud.GetHudVisibility();
			panel = hud.GetHudPanelWidget();
		}
		if (!visibility || !panel)
		{
			result.ok = false;
			result.error = "hud_unavailable";
			return true;
		}
		MCPGameplayState state = new MCPGameplayState();
		state.controls_suppressed = m_ControlsSuppressed;
		state.engine_controls_disabled = mission.IsControlDisabled();
		state.hud_shown = panel.IsVisible();
		state.player_simulation_disabled = m_PlayerSimulationDisabled;
		MCPHudState hudState = new MCPHudState();
		hudState.hud_hide = visibility.IsContextFlagActive(EHudContextFlags.HUD_HIDE);
		hudState.quickbar_hide = visibility.IsContextFlagActive(EHudContextFlags.QUICKBAR_HIDE);
		hudState.visible = !hudState.hud_hide && !hudState.quickbar_hide;
		result.gameplay = state;
		result.hud = hudState;
		result.ok = true;
		return true;
	}

	protected bool DispatchCameraGet(MCPCommand command, MCPResult result)
	{
		string mode = "get";
		if (command.args && command.args.cam_mode != "")
		{
			mode = command.args.cam_mode;
		}

		result.ok = true;
		result.camera = BuildCameraResult(mode);
		return true;
	}

	// f47b: the restore_gameplay tool re-reads camera_get as soon as this reply
	// lands and needs view=player, so while a staticcamera release is still
	// handing off to the free camera the reply is a job, posted by
	// MCP_PostJobSuccess once the handoff has finished. It counts as exclusive
	// (HasExclusiveJob), so camera_set answers busy meanwhile. True when queued.
	protected bool QueueRestoreGameplayJob(MCPCommand command, MCPResult result)
	{
		if (!m_CameraHandoffPending)
		{
			return false;
		}

		MCPJob job = new MCPJob();
		job.id = command.id;
		job.kind = "restore_gameplay";
		job.deadline_s = m_JobRunner.GetElapsedS() + CAMERA_JOB_TIMEOUT_S;
		job.tick_poll_sent = result.tick_poll_sent;
		job.tick_poll_callback = result.tick_poll_callback;
		job.tick_dispatch = result.tick_dispatch;
		m_JobRunner.AddJob(job);

		Log("client job queued id=" + job.id + " kind=restore_gameplay deadline_s=" + job.deadline_s);
		return true;
	}

	protected bool DispatchVehicleGetInClient(MCPCommand command, MCPResult result)
	{
		vector seatPos;
		if (!command.args || !ArrayToVector(command.args.pos, seatPos))
		{
			result.ok = false;
			result.error = "no_pos";
			return true;
		}

		if (command.args.seat < 0 || command.args.seat > 63)
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}

		if (HasExclusiveJob())
		{
			result.ok = false;
			result.error = "busy";
			return true;
		}

		MCPJob job = new MCPJob();
		job.id = command.id;
		job.kind = "vehicle_get_in";
		job.args = command.args;
		job.phase = DRIVE_CLIENT_PHASE_PREP;
		job.deadline_s = m_JobRunner.GetElapsedS() + DRIVE_CLIENT_TIMEOUT_S;
		job.prep_deadline_s = m_JobRunner.GetElapsedS() + DRIVE_CLIENT_PREP_TIMEOUT_S;
		job.net_strategy = -1;
		job.tick_poll_sent = result.tick_poll_sent;
		job.tick_poll_callback = result.tick_poll_callback;
		job.tick_dispatch = result.tick_dispatch;
		m_JobRunner.AddJob(job);

		Log("client job queued id=" + job.id + " kind=vehicle_get_in deadline_s=" + job.deadline_s);
		return false;
	}

	protected bool DispatchEngineSet(MCPCommand command, MCPResult result)
	{
		string mode = "";
		string carError = "";
		MotorbikeScript bike = null;
		CarScript car = ResolveOwnedCar(carError);
		if (!car && carError == "not_a_car")
		{
			bike = ResolveOwnedMotorbike(carError);
		}

		if (!car && !bike)
		{
			result.ok = false;
			result.error = carError;
			return true;
		}

		if (command.args)
		{
			mode = command.args.mode;
		}

		if (mode == "start")
		{
			if (car)
			{
				car.EngineStart();
			}
			else
			{
				bike.EngineStart();
			}
		}
		else if (mode == "stop")
		{
			if (car)
			{
				car.EngineStop();
			}
			else
			{
				bike.EngineStop();
			}
		}
		else
		{
			result.ok = false;
			result.error = "bad_mode";
			return true;
		}

		if (!car)
		{
			result.engine_on_server = bike.EngineIsOn();
			result.ok = true;
			return true;
		}

		result.engine_on_server = car.EngineIsOn();
		result.ok = true;
		return true;
	}

	protected bool DispatchVehicleControl(MCPCommand command, MCPResult result)
	{
		MCPArgs args;
		CarScript car;
		MotorbikeScript bike = null;
		string carError = "";
		float throttle = 0.0;
		float steer = 0.0;
		float brake = 0.0;
		float handbrake = 0.0;
		float ttl = VEHICLE_CONTROL_DEFAULT_TTL_S;
		float holdTtl = 0.0;

		if (!command.args)
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}

		args = command.args;
		throttle = args.throttle;
		steer = args.steer;
		brake = args.brake;
		handbrake = args.handbrake;

		if (throttle < 0.0 || throttle > 1.0 || !IsFiniteFloat(throttle))
		{
			result.ok = false;
			result.error = "bad_throttle";
			return true;
		}

		if (steer < -1.0 || steer > 1.0 || !IsFiniteFloat(steer))
		{
			result.ok = false;
			result.error = "bad_steer";
			return true;
		}

		if (brake < 0.0 || brake > 1.0 || !IsFiniteFloat(brake))
		{
			result.ok = false;
			result.error = "bad_brake";
			return true;
		}

		if ((handbrake != 0.0 && handbrake != 1.0) || !IsFiniteFloat(handbrake))
		{
			result.ok = false;
			result.error = "bad_handbrake";
			return true;
		}

		car = ResolveOwnedCar(carError);
		if (!car && carError == "not_a_car")
		{
			bike = ResolveOwnedMotorbike(carError);
		}

		if (!car && !bike)
		{
			result.ok = false;
			result.error = carError;
			return true;
		}

		holdTtl = args.hold_ttl_s;
		if (holdTtl > 0.0 && holdTtl <= VEHICLE_CONTROL_MAX_TTL_S && IsFiniteFloat(holdTtl))
		{
			ttl = holdTtl;
		}

		if (!car)
		{
			MCPCarDrive.SetMotorbike(bike, throttle, steer, brake, handbrake, GetGame().GetTickTime() + ttl);
			result.engine_on_server = bike.EngineIsOn();
			result.ok = true;
			return true;
		}

		MCPCarDrive.Set(car, throttle, steer, brake, handbrake, GetGame().GetTickTime() + ttl);
		result.engine_on_server = car.EngineIsOn();
		result.ok = true;
		return true;
	}

	protected bool IsStrictFinite(float value)
	{
		if (value != value)
		{
			return false;
		}
		if (value >= float.MAX)
		{
			return false;
		}
		if (value <= -float.MAX)
		{
			return false;
		}
		return true;
	}

	// Dead, unconscious, restrained, in a vehicle, or no weapon: fail closed.
	protected string WeaponActorError(PlayerBase player)
	{
		Weapon_Base held;
		if (!player)
		{
			return "no_player";
		}
		if (!player.IsAlive())
		{
			return "player_dead";
		}
		if (player.IsUnconscious())
		{
			return "player_unconscious";
		}
		if (player.IsRestrained())
		{
			return "player_restrained";
		}
		if (player.IsInVehicle())
		{
			return "player_in_vehicle";
		}
		held = Weapon_Base.Cast(player.GetEntityInHands());
		if (!held)
		{
			return "no_weapon_in_hands";
		}
		return "";
	}

	protected MCPJob QueueWeaponJob(MCPCommand command, MCPResult result, string verb, int generation)
	{
		MCPJob job = new MCPJob();
		job.id = command.id;
		job.kind = "weapon_action";
		job.generation = generation;
		job.sim_seen = MCPWeaponControl.SimTick();
		job.deadline_s = m_JobRunner.GetElapsedS() + WEAPON_READ_TIMEOUT_S;
		job.tick_poll_sent = result.tick_poll_sent;
		job.tick_poll_callback = result.tick_poll_callback;
		job.tick_dispatch = result.tick_dispatch;
		job.weapon_action = new MCPWeaponAction();
		job.weapon_action.verb = verb;
		m_JobRunner.AddJob(job);
		return job;
	}

	protected bool DispatchWeaponRaise(MCPCommand command, MCPResult result)
	{
		PlayerBase player;
		string actorError;
		string requestError;
		float holdTtl;
		int generation;
		MCPJob job;
		if (!m_JobRunner)
		{
			result.ok = false;
			result.error = "client_not_in_game";
			return true;
		}
		if (!command.args)
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}
		player = PlayerBase.Cast(GetGame().GetPlayer());
		actorError = WeaponActorError(player);
		if (actorError != "")
		{
			result.ok = false;
			result.error = actorError;
			return true;
		}
		if (!player.GetInputController())
		{
			result.ok = false;
			result.error = "no_input_controller";
			return true;
		}
		holdTtl = command.args.hold_ttl_s;
		if (!IsStrictFinite(holdTtl))
		{
			result.ok = false;
			result.error = "bad_hold_ttl_s";
			return true;
		}
		if (holdTtl <= 0.0)
		{
			result.ok = false;
			result.error = "bad_hold_ttl_s";
			return true;
		}
		if (holdTtl > MCPWeaponControl.RAISE_MAX_TTL_S)
		{
			result.ok = false;
			result.error = "bad_hold_ttl_s";
			return true;
		}
		// Multiplayer: the server holds its own copy of the override, so its
		// CanFire sees the weapon raised. Sent before the client override
		// changes: input_busy leaves both sides as they were.
		requestError = MCPWeaponControl.SendRaiseRequest(command.args.raised, holdTtl);
		if (requestError != "")
		{
			result.ok = false;
			result.error = requestError;
			return true;
		}
		if (command.args.raised)
		{
			generation = MCPWeaponControl.BeginRaise(player, holdTtl);
		}
		else
		{
			generation = MCPWeaponControl.BeginRelease(player);
			holdTtl = 0.0;
		}
		job = QueueWeaponJob(command, result, "weapon_raise", generation);
		job.weapon_action.hold_ttl_s = holdTtl;
		job.weapon_action.expires_at = MCPWeaponControl.RaiseDeadlineS();
		return false;
	}

	protected bool DispatchWeaponAim(MCPCommand command, MCPResult result)
	{
		PlayerBase player;
		string actorError;
		HumanCommandWeapons hcw;
		float dx;
		float dy;
		int generation;
		MCPJob job;
		if (!m_JobRunner)
		{
			result.ok = false;
			result.error = "client_not_in_game";
			return true;
		}
		if (!command.args)
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}
		player = PlayerBase.Cast(GetGame().GetPlayer());
		actorError = WeaponActorError(player);
		if (actorError != "")
		{
			result.ok = false;
			result.error = actorError;
			return true;
		}
		if (!player.GetInputController())
		{
			result.ok = false;
			result.error = "no_input_controller";
			return true;
		}
		dx = command.args.dx;
		dy = command.args.dy;
		if (!IsStrictFinite(dx))
		{
			result.ok = false;
			result.error = "bad_dx";
			return true;
		}
		if (dx > MCPWeaponControl.AIM_CHANGE_ABS_MAX)
		{
			result.ok = false;
			result.error = "bad_dx";
			return true;
		}
		if (dx < -MCPWeaponControl.AIM_CHANGE_ABS_MAX)
		{
			result.ok = false;
			result.error = "bad_dx";
			return true;
		}
		if (!IsStrictFinite(dy))
		{
			result.ok = false;
			result.error = "bad_dy";
			return true;
		}
		if (dy > MCPWeaponControl.AIM_CHANGE_ABS_MAX)
		{
			result.ok = false;
			result.error = "bad_dy";
			return true;
		}
		if (dy < -MCPWeaponControl.AIM_CHANGE_ABS_MAX)
		{
			result.ok = false;
			result.error = "bad_dy";
			return true;
		}
		hcw = player.GetCommandModifier_Weapons();
		if (!hcw)
		{
			result.ok = false;
			result.error = "aim_unreadable";
			return true;
		}
		// L1b: a look still turning the player is not fought with an aim.
		if (MCPLookAtControl.IsRunning())
		{
			result.ok = false;
			result.error = "busy";
			return true;
		}
		// L1 (#363 follow-up): a converged look's server copy stops before the aim.
		MCPLookAtControl.ReleaseServerCopy();
		generation = MCPWeaponControl.BeginAim(player, dx, dy);
		job = QueueWeaponJob(command, result, "weapon_aim", generation);
		job.weapon_action.aim_lr_before = hcw.GetBaseAimingAngleLR();
		job.weapon_action.aim_ud_before = hcw.GetBaseAimingAngleUD();
		return false;
	}

	protected bool DispatchWeaponFire(MCPCommand command, MCPResult result)
	{
		PlayerBase player;
		string actorError;
		int generation;
		if (!m_JobRunner)
		{
			result.ok = false;
			result.error = "client_not_in_game";
			return true;
		}
		player = PlayerBase.Cast(GetGame().GetPlayer());
		actorError = WeaponActorError(player);
		if (actorError != "")
		{
			result.ok = false;
			result.error = actorError;
			return true;
		}
		generation = MCPWeaponControl.BeginFire(player);
		QueueWeaponJob(command, result, "weapon_fire", generation);
		return false;
	}

	protected bool DispatchWeaponSights(MCPCommand command, MCPResult result)
	{
		PlayerBase player;
		string actorError;
		Weapon_Base held;
		ItemOptics optic;
		string mode;
		int generation;
		MCPJob job;
		if (!m_JobRunner)
		{
			result.ok = false;
			result.error = "client_not_in_game";
			return true;
		}
		if (!command.args)
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}
		player = PlayerBase.Cast(GetGame().GetPlayer());
		actorError = WeaponActorError(player);
		if (actorError != "")
		{
			result.ok = false;
			result.error = actorError;
			return true;
		}
		mode = command.args.mode;
		held = Weapon_Base.Cast(player.GetEntityInHands());
		// HandleADS (dayzplayerimplement.c:1970-1976). SetOptics only sets
		// m_CameraOptics (dayzplayerimplement.c:380-393); SwitchOptics enters
		// the optic (dayzplayerimplement.c:425-449). none is ExitSights
		// (dayzplayerimplement.c:396-422), which leaves both.
		if (mode == "ironsights")
		{
			if (!held.CanEnterIronsights())
			{
				result.ok = false;
				result.error = "no_ironsights";
				return true;
			}
			optic = held.GetAttachedOptics();
			player.SwitchOptics(optic, false);
			player.SetIronsights(true);
		}
		else if (mode == "optics")
		{
			optic = held.GetAttachedOptics();
			if (!optic)
			{
				result.ok = false;
				result.error = "no_optics";
				return true;
			}
			player.SetIronsights(false);
			player.SwitchOptics(optic, true);
		}
		else if (mode == "none")
		{
			player.ExitSights();
		}
		else
		{
			result.ok = false;
			result.error = "bad_mode";
			return true;
		}
		generation = MCPWeaponControl.BeginSights(player);
		job = QueueWeaponJob(command, result, "weapon_sights", generation);
		job.weapon_action.mode = mode;
		return false;
	}

	protected Transport ResolveLiveSeatedTransport(PlayerBase player)
	{
		if (!player)
		{
			return null;
		}

		Transport transport = Transport.Cast(player.GetParent());
		if (!transport)
		{
			return null;
		}

		int crewIndex = transport.CrewMemberIndex(player);
		if (crewIndex < 0)
		{
			return null;
		}

		return transport;
	}

	protected bool DispatchVehicleTelemetry(MCPCommand command, MCPResult result)
	{
		PlayerBase player;
		HumanCommandVehicle vehicleCommand;
		Transport transport;
		Transport seatedTransport;
		CarScript car;
		PlayerIdentity ownerIdentity;
		int lowBits = 0;
		int highBits = 0;
		bool usePos = false;

		result.ok = true;
		result.found = false;
		result.seated = false;
		result.seat = "";
		result.type = "";
		result.classname = "";

		if (command.args && command.args.pos && command.args.pos.Count() > 0)
		{
			if (command.args.pos.Count() != 3 || !IsFiniteFloat(command.args.pos.Get(0)) || !IsFiniteFloat(command.args.pos.Get(1)) || !IsFiniteFloat(command.args.pos.Get(2)) || command.args.pos.Get(0) * 0.0 != 0.0 || command.args.pos.Get(1) * 0.0 != 0.0 || command.args.pos.Get(2) * 0.0 != 0.0)
			{
				result.ok = false;
				result.error = "bad_args";
				return true;
			}

			usePos = true;
		}

		player = PlayerBase.Cast(GetGame().GetPlayer());
		if (!player)
		{
			return true;
		}

		seatedTransport = ResolveLiveSeatedTransport(player);
		if (usePos)
		{
			transport = FindTransportNearClient(Vector(command.args.pos.Get(0), command.args.pos.Get(1), command.args.pos.Get(2)));
		}
		else
		{
			transport = seatedTransport;
		}

		if (!transport)
		{
			return true;
		}

		result.found = true;
		result.seated = transport == seatedTransport;
		result.seat = "";
		if (result.seated)
		{
			result.seat = "unknown";
		}
		result.type = transport.GetType();
		result.classname = transport.ClassName();
		// Same vector as vehicle_trace direction_x/y/z (Object.GetDirection, object.c:320).
		result.direction = new array<float>();
		VectorToArray(transport.GetDirection(), result.direction);

		vehicleCommand = player.GetCommand_Vehicle();
		if (result.seated && vehicleCommand && vehicleCommand.GetTransport() == transport)
		{
			result.seat = VehicleTelemetrySeatToken(vehicleCommand.GetVehicleSeat());
		}

		car = CarScript.Cast(transport);
		if (!car)
		{
			return true;
		}

		result.speedo_max = car.GetSpeedometer();
		result.gear = car.GetGear();
		// Transport.LightIsOn: true when lights are on (transport.c:229-230).
		result.lights_on_client = car.LightIsOn();
		result.engine_on_server = car.EngineIsOn();
		result.net_strategy = EncodeNetworkMoveStrategy(car.GetNetworkMoveStrategy());
		result.pos_real = new array<float>();
		VectorToArray(car.GetPosition(), result.pos_real);
		result.is_owner = car.IsOwner();
		result.is_authority_owner = car.IsAuthorityOwner();

		ownerIdentity = car.GetOwnerIdentity();
		if (ownerIdentity)
		{
			result.owner_identity = ownerIdentity.GetPlainId();
		}
		else
		{
			result.owner_identity = "";
		}

		car.GetNetworkID(lowBits, highBits);
		result.net_id_low = lowBits;
		result.net_id_high = highBits;
		result.ok = true;
		return true;
	}

	protected string VehicleTelemetrySeatToken(int vehicleSeat)
	{
		if (vehicleSeat == DayZPlayerConstants.VEHICLESEAT_DRIVER)
		{
			return "driver";
		}
		if (vehicleSeat == DayZPlayerConstants.VEHICLESEAT_CODRIVER)
		{
			return "codriver";
		}
		if (vehicleSeat == DayZPlayerConstants.VEHICLESEAT_PASSENGER_L)
		{
			return "passenger_left";
		}
		if (vehicleSeat == DayZPlayerConstants.VEHICLESEAT_PASSENGER_R)
		{
			return "passenger_right";
		}

		return "unknown";
	}

	protected bool DispatchVehicleTrace(MCPCommand command, MCPResult result)
	{
		if (!command.args)
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}

		MCPArgs args = command.args;
		if (args.mode != "start" && args.mode != "status" && args.mode != "stop" && args.mode != "read" && args.mode != "clear" && args.mode != "dump")
		{
			result.ok = false;
			result.error = "bad_mode";
			return true;
		}
		if (!IsValidTraceId(args.trace_id) || args.cursor < 0 || args.limit < 1 || args.limit > 64 || args.sample_hz < 20 || args.sample_hz > 60 || args.max_samples < 2 || args.max_samples > 8192)
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}

		if (args.mode == "start")
		{
			PlayerBase player = PlayerBase.Cast(GetGame().GetPlayer());
			if (!player)
			{
				result.ok = false;
				result.error = "no_player";
				return true;
			}

			HumanCommandVehicle vehicleCommand = player.GetCommand_Vehicle();
			if (!vehicleCommand)
			{
				result.ok = false;
				result.error = "not_seated";
				return true;
			}
			if (vehicleCommand.GetVehicleSeat() != DayZPlayerConstants.VEHICLESEAT_DRIVER)
			{
				result.ok = false;
				result.error = "not_driver";
				return true;
			}

			CarScript car = CarScript.Cast(vehicleCommand.GetTransport());
			if (!car)
			{
				result.ok = false;
				result.error = "no_vehicle";
				return true;
			}
			if (!car.IsOwner())
			{
				result.ok = false;
				result.error = "not_owner";
				return true;
			}
			if (!MCPVehicleTrace.Start(car, args.trace_id, args.sample_hz, args.max_samples))
			{
				result.ok = false;
				result.error = MCPVehicleTrace.GetLastError();
				return true;
			}

			result.trace = MCPVehicleTrace.View("start", args.trace_id, 0, 1);
			result.ok = result.trace != null;
			if (!result.ok)
			{
				result.error = MCPVehicleTrace.GetLastError();
			}
			return true;
		}

		if (!MCPVehicleTrace.Matches(args.trace_id))
		{
			result.ok = false;
			result.error = "trace_not_found";
			return true;
		}

		if (MCPVehicleTrace.IsActive())
		{
			PlayerBase currentPlayer = PlayerBase.Cast(GetGame().GetPlayer());
			HumanCommandVehicle currentCommand;
			CarScript currentCar;
			if (currentPlayer)
			{
				currentCommand = currentPlayer.GetCommand_Vehicle();
			}
			if (currentCommand)
			{
				currentCar = CarScript.Cast(currentCommand.GetTransport());
			}
			if (!currentCommand || currentCommand.GetVehicleSeat() != DayZPlayerConstants.VEHICLESEAT_DRIVER || currentCar != MCPVehicleTrace.GetCar() || !currentCar.IsOwner())
			{
				MCPVehicleTrace.Fail("driver_changed");
			}
		}

		if (args.mode == "stop")
		{
			if (!MCPVehicleTrace.Stop(args.trace_id))
			{
				result.ok = false;
				result.error = MCPVehicleTrace.GetLastError();
				return true;
			}
			result.trace = MCPVehicleTrace.View("stop", args.trace_id, 0, 1);
		}
		else if (args.mode == "clear")
		{
			MCPVehicleTraceRead clearView = MCPVehicleTrace.View("clear", args.trace_id, 0, 1);
			if (!clearView || !MCPVehicleTrace.Clear(args.trace_id))
			{
				result.ok = false;
				result.error = MCPVehicleTrace.GetLastError();
				return true;
			}
			result.trace = clearView;
		}
		else if (args.mode == "dump")
		{
			if (!MCPVehicleTrace.Dump(args.trace_id))
			{
				result.ok = false;
				result.error = MCPVehicleTrace.GetLastError();
				return true;
			}
			result.trace = MCPVehicleTrace.View("dump", args.trace_id, 0, 1);
		}
		else
		{
			result.trace = MCPVehicleTrace.View(args.mode, args.trace_id, args.cursor, args.limit);
		}

		if (!result.trace)
		{
			result.ok = false;
			result.error = MCPVehicleTrace.GetLastError();
			return true;
		}
		result.ok = true;
		return true;
	}

	protected bool DispatchVehicleRelease(MCPCommand command, MCPResult result)
	{
		MCPVehicleTrace.Abort("vehicle_release");
		MCPCarDrive.Clear();
		result.ok = true;
		return true;
	}

	// Client-only timeline of the local player's action and the item in hands
	// (ficha 5535). Sampling itself runs in OnTick via MCPAnimTimeline.Tick.
	protected bool DispatchAnimTimeline(MCPCommand command, MCPResult result)
	{
		if (!command.args)
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}

		MCPArgs args = command.args;
		if (args.mode != "start" && args.mode != "status" && args.mode != "stop" && args.mode != "read" && args.mode != "clear")
		{
			result.ok = false;
			result.error = "bad_mode";
			return true;
		}
		if (!IsValidTraceId(args.trace_id) || args.cursor < 0 || args.limit < 1 || args.limit > MCPAnimTimeline.LIMIT_MAX)
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}
		if (args.sample_hz < MCPAnimTimeline.SAMPLE_HZ_MIN || args.sample_hz > MCPAnimTimeline.SAMPLE_HZ_MAX || args.max_samples < MCPAnimTimeline.MAX_SAMPLES_MIN || args.max_samples > MCPAnimTimeline.MAX_SAMPLES_MAX)
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}
		if (!MCPAnimTimeline.SourcesOk(args.sources))
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}

		if (args.mode == "start")
		{
			if (!MCPAnimTimeline.Start(args.trace_id, args.sample_hz, args.max_samples, args.sources))
			{
				result.ok = false;
				result.error = MCPAnimTimeline.GetLastError();
				return true;
			}

			result.timeline = MCPAnimTimeline.View("start", args.trace_id, 0, 1);
			result.ok = result.timeline != null;
			if (!result.ok)
			{
				result.error = MCPAnimTimeline.GetLastError();
			}
			return true;
		}

		if (!MCPAnimTimeline.Matches(args.trace_id))
		{
			result.ok = false;
			result.error = "trace_not_found";
			return true;
		}

		if (args.mode == "stop")
		{
			if (!MCPAnimTimeline.Stop(args.trace_id))
			{
				result.ok = false;
				result.error = MCPAnimTimeline.GetLastError();
				return true;
			}
			result.timeline = MCPAnimTimeline.View("stop", args.trace_id, 0, 1);
		}
		else if (args.mode == "clear")
		{
			// The header is read before the wipe: it is the last view of the trace.
			MCPAnimTimelineRead clearView = MCPAnimTimeline.View("clear", args.trace_id, 0, 1);
			if (!clearView || !MCPAnimTimeline.Clear(args.trace_id))
			{
				result.ok = false;
				result.error = MCPAnimTimeline.GetLastError();
				return true;
			}
			result.timeline = clearView;
		}
		else
		{
			result.timeline = MCPAnimTimeline.View(args.mode, args.trace_id, args.cursor, args.limit);
		}

		if (!result.timeline)
		{
			result.ok = false;
			result.error = MCPAnimTimeline.GetLastError();
			return true;
		}
		result.ok = true;
		return true;
	}

	// player_move (c1cb): walk the local on-foot player through the engine's
	// own move command (MCPPlayerMoveControl, MCP_PlayerMove.c). hold answers
	// after its release (a job), press answers at once, release ends the active
	// move. Every refusal comes before anything moves, and the server's copy is
	// sent before the owner's overrides change.
	protected bool DispatchPlayerMove(MCPCommand command, MCPResult result)
	{
		MCPArgs args;
		MCPPlayerMove reply;
		MCPPlayerMoveRequest request;
		PlayerBase player;
		MCPJob job;
		vector target;
		string refusal;
		string serverRequest;
		int generation;
		float nowS;
		if (!m_JobRunner)
		{
			result.ok = false;
			result.error = "client_not_in_game";
			return true;
		}
		// Client only. The Dispatch gate already needs a local player.
		if (GetGame().IsDedicatedServer())
		{
			result.ok = false;
			result.error = "client_not_in_game";
			return true;
		}
		if (!command.args)
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}
		args = command.args;
		if (args.mode != "hold" && args.mode != "press" && args.mode != "release")
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}
		reply = new MCPPlayerMove();
		reply.phase = args.mode;
		result.player_move = reply;
		if (args.mode == "release")
		{
			return ReleasePlayerMove(result, reply);
		}
		target = vector.Zero;
		if (args.direction == "to")
		{
			if (!ArrayToVector(args.to, target))
			{
				result.ok = false;
				result.error = "bad_to";
				return true;
			}
		}
		request = new MCPPlayerMoveRequest();
		request.phase = args.mode;
		request.speed = args.speed;
		request.direction = args.direction;
		request.angle_deg = args.angle_deg;
		request.heading_deg = args.heading;
		request.target = target;
		request.radius = args.radius;
		request.seconds = args.hold_ttl_s;
		if (args.mode == "hold")
		{
			request.seconds = args.hold_s;
		}
		refusal = MCPPlayerMoveControl.RequestRefusal(request);
		if (refusal != "")
		{
			result.ok = false;
			result.error = refusal;
			return true;
		}
		FillPlayerMoveRequest(reply, request);
		if (MCPPlayerMoveControl.IsActive() || m_JobRunner.CountOfKind("player_move") > 0)
		{
			result.ok = false;
			result.error = "player_move_busy";
			return true;
		}
		// L1b: a look still turning the player is not fought with a move,
		// which would also end the look's server copy (move_started).
		if (MCPLookAtControl.IsRunning())
		{
			result.ok = false;
			result.error = "busy";
			return true;
		}
		player = PlayerBase.Cast(GetGame().GetPlayer());
		refusal = MCPPlayerMoveControl.StartRefusal(player);
		if (refusal != "")
		{
			result.ok = false;
			result.error = refusal;
			return true;
		}
		refusal = MCPPlayerMoveControl.DistanceRefusal(player, request);
		if (refusal != "")
		{
			result.ok = false;
			result.error = refusal;
			return true;
		}
		// The owner's overrides alone do not move the player in multiplayer
		// (inbox 4485), so the server applies the same move to its copy
		// (MCP_PlayerMove.c). Sent first: input_busy leaves both sides as they were.
		request.move_id = MCPPlayerMoveControl.NextMoveId();
		serverRequest = MCPPlayerMoveControl.SendStart(request);
		if (serverRequest == "conn_gen_unknown")
		{
			result.ok = false;
			result.error = "conn_gen_unknown";
			return true;
		}
		if (serverRequest == "input_busy")
		{
			result.ok = false;
			result.error = "input_busy";
			return true;
		}
		nowS = GetGame().GetTickTime();
		generation = MCPPlayerMoveControl.Begin(player, request, nowS, serverRequest);
		FillPlayerMoveRecord(reply);
		if (args.mode == "press")
		{
			result.ok = true;
			return true;
		}
		job = new MCPJob();
		job.id = command.id;
		job.kind = "player_move";
		job.generation = generation;
		job.deadline_s = m_JobRunner.GetElapsedS() + PLAYER_MOVE_JOB_SLACK_S + request.seconds;
		job.tick_poll_sent = result.tick_poll_sent;
		job.tick_poll_callback = result.tick_poll_callback;
		job.tick_dispatch = result.tick_dispatch;
		job.player_move = reply;
		m_JobRunner.AddJob(job);
		return false;
	}

	// release ends the active move, in practice a press: the tool keeps a
	// session's calls waiting while its hold runs, so a hold has answered before
	// that session can send this (were a hold ended here, its job would answer
	// aborted). With no move active it is not_held, which carries the last
	// release when there was one.
	protected bool ReleasePlayerMove(MCPResult result, MCPPlayerMove reply)
	{
		if (MCPPlayerMoveControl.IsActive())
		{
			MCPPlayerMoveControl.ReleaseAll("phase");
			FillPlayerMoveRequest(reply, MCPPlayerMoveControl.Request());
			FillPlayerMoveRecord(reply);
			FillPlayerMoveRelease(reply);
			result.ok = true;
			return true;
		}
		if (MCPPlayerMoveControl.HasReleased())
		{
			FillPlayerMoveRequest(reply, MCPPlayerMoveControl.Request());
			FillPlayerMoveRecord(reply);
			FillPlayerMoveRelease(reply);
		}
		result.ok = false;
		result.error = "not_held";
		return true;
	}

	// The request echo: the speed name and value, the direction and its value.
	protected void FillPlayerMoveRequest(MCPPlayerMove reply, MCPPlayerMoveRequest request)
	{
		if (!request)
		{
			return;
		}
		reply.speed = MCPPlayerMoveControl.SpeedName(request.speed);
		reply.speed_value = request.speed;
		reply.direction = request.direction;
		reply.angle_deg = request.angle_deg;
		reply.heading_deg = request.heading_deg;
		if (request.direction == "to")
		{
			VectorToArray(request.target, reply.to);
			reply.arrive_radius_m = request.radius;
		}
	}

	// The start of the active or last move.
	protected void FillPlayerMoveRecord(MCPPlayerMove reply)
	{
		reply.move_id = MCPPlayerMoveControl.Generation();
		VectorToArray(MCPPlayerMoveControl.StartPos(), reply.start_pos);
		reply.start_tick = MCPPlayerMoveControl.StartTick();
		reply.start_tick_time_s = MCPPlayerMoveControl.StartS();
		reply.release_due_s = MCPPlayerMoveControl.DueS();
		reply.server_request = MCPPlayerMoveControl.ServerRequest();
		reply.applied_angle_deg = MCPPlayerMoveControl.AppliedAngleDeg();
		reply.command_ticks = MCPPlayerMoveControl.CommandTicks();
	}

	// The last release: why, when, where, and the horizontal distance covered.
	protected void FillPlayerMoveRelease(MCPPlayerMove reply)
	{
		vector startPos;
		vector endPos;
		reply.released_by = MCPPlayerMoveControl.ReleasedBy();
		reply.release_tick = MCPPlayerMoveControl.ReleaseTick();
		reply.release_tick_time_s = MCPPlayerMoveControl.ReleaseTimeS();
		reply.arrived = MCPPlayerMoveControl.ReleaseArrived();
		reply.applied_angle_deg = MCPPlayerMoveControl.AppliedAngleDeg();
		reply.command_ticks = MCPPlayerMoveControl.CommandTicks();
		if (!MCPPlayerMoveControl.ReleasePosKnown())
		{
			return;
		}
		startPos = MCPPlayerMoveControl.StartPos();
		endPos = MCPPlayerMoveControl.ReleasePos();
		VectorToArray(endPos, reply.end_pos);
		reply.distance_m = MCPPlayerMoveControl.HorizontalDistance(startPos, endPos);
	}

	// player_trace (4ae5): the local player's per-frame trace on this owner
	// client (MCPPlayerTrace). Sampling runs in OnTick via MCPPlayerTrace.Tick.
	// No seat is needed and the lifecycle is vehicle_trace's.
	protected bool DispatchPlayerTrace(MCPCommand command, MCPResult result)
	{
		MCPArgs args;
		PlayerBase player;
		MCPPlayerTraceRead clearView;
		if (!command.args)
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}
		args = command.args;
		if (args.mode != "start" && args.mode != "status" && args.mode != "stop" && args.mode != "read" && args.mode != "clear" && args.mode != "dump")
		{
			result.ok = false;
			result.error = "bad_mode";
			return true;
		}
		if (!IsValidTraceId(args.trace_id) || args.cursor < 0 || args.limit < 1 || args.limit > MCPPlayerTrace.LIMIT_MAX)
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}
		if (args.sample_hz < MCPPlayerTrace.SAMPLE_HZ_MIN || args.sample_hz > MCPPlayerTrace.SAMPLE_HZ_MAX || args.max_samples < MCPPlayerTrace.MAX_SAMPLES_MIN || args.max_samples > MCPPlayerTrace.MAX_SAMPLES_MAX)
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}

		if (args.mode == "start")
		{
			player = PlayerBase.Cast(GetGame().GetPlayer());
			if (!MCPPlayerTrace.Start(player, args.trace_id, args.sample_hz, args.max_samples))
			{
				result.ok = false;
				result.error = MCPPlayerTrace.GetLastError();
				return true;
			}
			result.player_trace = MCPPlayerTrace.View("start", args.trace_id, 0, 1);
			result.ok = result.player_trace != null;
			if (!result.ok)
			{
				result.error = MCPPlayerTrace.GetLastError();
			}
			return true;
		}

		if (!MCPPlayerTrace.Matches(args.trace_id))
		{
			result.ok = false;
			result.error = "trace_not_found";
			return true;
		}
		// A dead or changed local player stops the trace before it answers.
		if (MCPPlayerTrace.IsActive())
		{
			MCPPlayerTrace.CheckPlayer();
		}

		if (args.mode == "stop")
		{
			if (!MCPPlayerTrace.Stop(args.trace_id))
			{
				result.ok = false;
				result.error = MCPPlayerTrace.GetLastError();
				return true;
			}
			result.player_trace = MCPPlayerTrace.View("stop", args.trace_id, 0, 1);
		}
		else if (args.mode == "clear")
		{
			// The header is read before the wipe: it is the last view of the trace.
			clearView = MCPPlayerTrace.View("clear", args.trace_id, 0, 1);
			if (!clearView || !MCPPlayerTrace.Clear(args.trace_id))
			{
				result.ok = false;
				result.error = MCPPlayerTrace.GetLastError();
				return true;
			}
			result.player_trace = clearView;
		}
		else if (args.mode == "dump")
		{
			if (!MCPPlayerTrace.Dump(args.trace_id))
			{
				result.ok = false;
				result.error = MCPPlayerTrace.GetLastError();
				return true;
			}
			result.player_trace = MCPPlayerTrace.View("dump", args.trace_id, 0, 1);
		}
		else
		{
			result.player_trace = MCPPlayerTrace.View(args.mode, args.trace_id, args.cursor, args.limit);
		}

		if (!result.player_trace)
		{
			result.ok = false;
			result.error = MCPPlayerTrace.GetLastError();
			return true;
		}
		result.ok = true;
		return true;
	}

	protected bool DispatchUiTree(MCPCommand command, MCPResult result)
	{
		MCPArgs args = command.args;
		BeginUiRequest(args, result);
		string error = "";
		Widget root = ResolveUiRoot(args, error);
		if (!root)
		{
			result.ok = false;
			result.error = error;
			return true;
		}
		// The active-menu legacy (root and path both empty) is not a name match,
		// so it carries no matched_path.
		if (UiRequestNamesTarget(args))
		{
			FillUiMatchedPath(root, result);
		}

		int limit = UI_TREE_DEFAULT_LIMIT;
		if (args && args.limit > 0)
		{
			limit = args.limit;
		}
		if (limit > UI_TREE_MAX_LIMIT)
		{
			limit = UI_TREE_MAX_LIMIT;
		}

		MCPUiSnapshot snap = new MCPUiSnapshot();
		CollectUiNodes(root, snap, limit);
		result.ui = snap;
		result.ok = true;
		return true;
	}

	protected bool DispatchChatRead(MCPCommand command, MCPResult result)
	{
		MissionGameplay mission;
		MCPChatLog chatLog;
		int marker;
		int maxLines;
		mission = MissionGameplay.Cast(GetGame().GetMission());
		if (!mission)
		{
			result.ok = false;
			result.error = "client_not_in_game";
			return true;
		}
		marker = 0;
		maxLines = MCPChatLog.MAX_LINES_DEFAULT;
		if (command.args)
		{
			if (command.args.marker < 0 || command.args.max_lines < 0 || command.args.max_lines > MCPChatLog.MAX_LINES_MAX)
			{
				result.ok = false;
				result.error = "bad_args";
				return true;
			}
			marker = command.args.marker;
			if (command.args.max_lines > 0)
			{
				maxLines = command.args.max_lines;
			}
		}
		chatLog = mission.GetMCPChatLog();
		result.chat_read = chatLog.Read(marker, maxLines);
		result.ok = true;
		return true;
	}

	protected bool DispatchUiSetText(MCPCommand command, MCPResult result)
	{
		BeginUiRequest(command.args, result);
		if (command.args)
		{
			// Only set-text echoes the text, and it echoes "" too: an empty
			// write is a valid request, not an absent field.
			result.ui_request.requested_text = command.args.text;
		}
		if (!command.args || command.args.path == "")
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}

		string error = "";
		Widget target = ResolveUiRoot(command.args, error);
		if (!target)
		{
			result.ok = false;
			result.error = error;
			return true;
		}
		FillUiMatchedPath(target, result);

		string text = command.args.text;
		EditBoxWidget editBox = EditBoxWidget.Cast(target);
		if (editBox)
		{
			editBox.SetText(text);
		}
		else
		{
			MultilineEditBoxWidget multi = MultilineEditBoxWidget.Cast(target);
			if (multi)
			{
				multi.SetText(text);
			}
			else
			{
				ButtonWidget btn = ButtonWidget.Cast(target);
				if (btn)
				{
					btn.SetText(text);
				}
				else
				{
					// Checked last on purpose: the widgets above may derive from
					// TextWidget, and Cast would claim them first. SetText exists
					// (1_core\proto\enwidgets.c:195) but GetText does not, so this
					// write is not readable back through ui_tree.
					TextWidget label = TextWidget.Cast(target);
					if (label)
					{
						label.SetText(text);
					}
					else
					{
						result.ok = false;
						result.error = "text_not_writable";
						return true;
					}
				}
			}
		}

		MCPUiSnapshot snap = new MCPUiSnapshot();
		MCPUiNode node = new MCPUiNode();
		FillUiNode(target, node);
		snap.nodes.Insert(node);
		result.ui = snap;
		result.ok = true;
		return true;
	}

	//! ui_click(path, root?, button, mode, bubble). Resolution comes first and is
	//! shared with the other UI verbs: an absent or ambiguous target returns
	//! before any handler runs. mode is normalised only after the unique match:
	//! "" is direct, and direct keeps the legacy lookup up to the first handler
	//! and its return. `complete` hands the resolved target to
	//! DispatchUiClickComplete (down->up->click at the measured centre), the only
	//! reader of `bubble`, so direct never reads it.
	protected bool DispatchUiClick(MCPCommand command, MCPResult result)
	{
		BeginUiRequest(command.args, result);
		if (!command.args || command.args.path == "")
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}

		int mouseButton = command.args.button;
		if (mouseButton < 0 || mouseButton > 2)
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}

		string error = "";
		Widget target = ResolveUiRoot(command.args, error);
		if (!target)
		{
			result.ok = false;
			result.error = error;
			return true;
		}
		FillUiMatchedPath(target, result);

		string mode = command.args.mode;
		if (mode == "")
		{
			mode = "direct";
		}
		if (mode == "complete")
		{
			return DispatchUiClickComplete(command, result, target, mouseButton);
		}
		if (mode != "direct")
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}

		string handlerName = "";
		bool didClick = InvokeUiClick(target, mouseButton, handlerName);
		result.user_id = target.GetUserID();
		result.handler = handlerName;
		result.clicked = didClick;
		if (!didClick)
		{
			result.ok = false;
			//! Empty name = the walk found no handler at all. A named handler that
			//! returned false ran and declined. Collapsing both codes would leave the
			//! verb unable to report a click that reached a handler and did nothing.
			if (handlerName == "")
			{
				result.error = "no_handler";
			}
			else
			{
				result.error = "not_handled";
			}
			return true;
		}

		result.ok = true;
		return true;
	}

	//! ui_click mode="complete" on the target DispatchUiClick resolved. The
	//! centre of its screen box (GetScreenPos/GetScreenSize,
	//! 1_core\proto\enwidgets.c:153-154), rounded to whole pixels, is the x, y
	//! of all three phases. OnMouseButtonDown, OnMouseButtonUp and OnClick then
	//! run in that order, each through the direct-mode walk (InvokeUiHandler)
	//! and each whatever the phases before it returned, because a real click
	//! delivers all three; bubble only decides whether a phase a handler
	//! declined moves on up the chain. This synthesizes handler calls in
	//! script: no OS input, no cursor move, no focus, no hit test, and
	//! engine-side widget state that only a real mouse drives (a button's
	//! pressed look) does not change. handler and clicked describe the click
	//! phase, as in direct mode. ok means a phase was consumed; otherwise
	//! no_handler means no phase found a handler and not_handled that handlers
	//! ran and none consumed.
	protected bool DispatchUiClickComplete(MCPCommand command, MCPResult result, Widget target, int mouseButton)
	{
		float screenX;
		float screenY;
		float screenW;
		float screenH;
		target.GetScreenPos(screenX, screenY);
		target.GetScreenSize(screenW, screenH);
		int centerX = Math.Round(screenX + screenW / 2.0);
		int centerY = Math.Round(screenY + screenH / 2.0);

		MCPUiClickSequence sequence = new MCPUiClickSequence();
		sequence.x = centerX;
		sequence.y = centerY;
		sequence.bubble = command.args.bubble;
		result.click_sequence = sequence;
		// Read before the phases run: a phase handler may unlink the target.
		result.user_id = target.GetUserID();

		MCPUiClickPhase down = RunUiClickPhase(target, "down", "OnMouseButtonDown", mouseButton, sequence);
		MCPUiClickPhase up = RunUiClickPhase(target, "up", "OnMouseButtonUp", mouseButton, sequence);
		MCPUiClickPhase click = RunUiClickPhase(target, "click", "OnClick", mouseButton, sequence);

		result.handler = click.handler;
		result.clicked = click.consumed;
		if (down.consumed || up.consumed || click.consumed)
		{
			result.ok = true;
			return true;
		}

		result.ok = false;
		if (down.received == 0 && up.received == 0 && click.received == 0)
		{
			result.error = "no_handler";
		}
		else
		{
			result.error = "not_handled";
		}
		return true;
	}

	//! One phase of a complete click: a fresh walk from the target at the
	//! sequence's centre and bubble setting. The phase joins the reply in the
	//! order the phases run.
	protected MCPUiClickPhase RunUiClickPhase(Widget target, string phaseName, string method, int mouseButton, MCPUiClickSequence sequence)
	{
		MCPUiClickPhase phase = new MCPUiClickPhase();
		phase.phase = phaseName;
		sequence.phases.Insert(phase);
		InvokeUiHandler(target, method, sequence.x, sequence.y, mouseButton, sequence.bubble, phase);
		return phase;
	}

	//! Hot UI iteration: rebuild a standalone preview root from a .layout on disk
	//! and report the engine rects of the resulting tree. $profile: is the only
	//! prefix the engine re-reads without a repack; an addon-prefixed path is
	//! served by the PBO and never sees a loose file (measured 2026-08-19).
	//! mode="close" unlinks the preview and loads nothing. The request echo
	//! carries the literal path on load and "" on close; `source` carries no UI
	//! meaning.
	protected bool DispatchUiReloadLayout(MCPCommand command, MCPResult result)
	{
		MCPArgs args = command.args;
		if (!args)
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}

		bool closing = (args.mode == "close");
		if (!closing && args.path == "")
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}

		if (!GetGame())
		{
			result.ok = false;
			result.error = "no_game";
			return true;
		}

		WorkspaceWidget workspace = GetGame().GetWorkspace();
		if (!workspace)
		{
			result.ok = false;
			result.error = "no_workspace";
			return true;
		}

		// Unlink first, always: CreateWidgets stacks a second root on top of the
		// first, and the returned snapshot would stop describing what is on screen.
		if (m_UiPreviewRoot)
		{
			m_UiPreviewRoot.Unlink();
			m_UiPreviewRoot = null;
		}

		MCPUiSnapshot snap = new MCPUiSnapshot();
		if (closing)
		{
			result.ui = snap;
			result.ui_request = new MCPUiRequestEcho();
			result.ui_request.requested_path = "";
			result.ok = true;
			Log("ui_reload_layout closed preview");
			return true;
		}

		// FileExist (1_core\proto\ensystem.c:397) resolves VFS paths and is the only
		// guard between here and a CTD: CreateWidgets on a missing layout dies inside
		// the native call, taking the client with it.
		if (!FileExist(args.path))
		{
			result.ok = false;
			result.error = "layout_not_found";
			return true;
		}

		m_UiPreviewRoot = workspace.CreateWidgets(args.path);
		if (!m_UiPreviewRoot)
		{
			result.ok = false;
			result.error = "layout_load_failed";
			return true;
		}

		int limit = UI_TREE_DEFAULT_LIMIT;
		if (args.limit > 0)
		{
			limit = args.limit;
		}
		if (limit > UI_TREE_MAX_LIMIT)
		{
			limit = UI_TREE_MAX_LIMIT;
		}

		CollectUiNodes(m_UiPreviewRoot, snap, limit);
		result.ui = snap;
		result.ui_request = new MCPUiRequestEcho();
		result.ui_request.requested_path = args.path;
		result.ok = true;
		Log(string.Format("ui_reload_layout loaded %1 nodes=%2", args.path, snap.nodes.Count()));
		return true;
	}

	//! Keyboard-focus a named widget. SetActiveWindow(resetFocus=false) first so
	//! the engine does not steal focus onto the first focusable child
	//! (1_core\proto\enwidgets.c:694). ok is GetFocus()==target, not "SetFocus
	//! ran"; a widget without inputs (TextWidget, NoFocus) fails with
	//! focus_not_taken while found stays true (enwidgets.c:697).
	protected bool DispatchUiFocus(MCPCommand command, MCPResult result)
	{
		MCPArgs args;
		string error;
		Widget target;
		Widget topmost;
		Widget parent;
		Widget focused;
		bool activeOk;
		string activeStr;
		string okStr;
		MCPUiSnapshot snap;
		MCPUiNode node;

		BeginUiRequest(command.args, result);
		if (!command.args || command.args.path == "")
		{
			result.ok = false;
			result.found = false;
			result.error = "bad_args";
			return true;
		}

		args = command.args;
		error = "";
		target = ResolveUiRoot(args, error);
		if (!target)
		{
			result.ok = false;
			result.found = false;
			result.error = error;
			return true;
		}

		result.found = true;
		FillUiMatchedPath(target, result);

		topmost = target;
		parent = topmost.GetParent();
		while (parent)
		{
			topmost = parent;
			parent = topmost.GetParent();
		}

		activeOk = SetActiveWindow(topmost, false);
		SetFocus(target);

		// The holder is compared by handle only. No name or path of the widget
		// that actually holds focus is serialised: ui_request.matched_path
		// identifies the target, and the holder's identity stays private.
		focused = GetFocus();
		result.ok = (focused == target);

		if (result.ok)
		{
			result.error = "";
		}
		else
		{
			result.error = "focus_not_taken";
		}

		snap = new MCPUiSnapshot();
		node = new MCPUiNode();
		FillUiNode(target, node);
		snap.nodes.Insert(node);
		result.ui = snap;

		// Enforce: a bool is not concatenated into a string anywhere in this file.
		// The one other place that logs one converts it first (:3221-3226); same here.
		activeStr = "0";
		if (activeOk)
		{
			activeStr = "1";
		}
		okStr = "0";
		if (result.ok)
		{
			okStr = "1";
		}
		Log("ui_focus path=" + args.path + " active=" + activeStr + " ok=" + okStr);
		return true;
	}

	protected bool DispatchUiDialog(MCPCommand command, MCPResult result)
	{
		if (!ValidateUiDialogArgs(command.args))
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}

		if (m_Dialog && m_Dialog.IsOpen())
		{
			MCPDialogResult rejected = new MCPDialogResult();
			rejected.state = "rejected";
			rejected.reason = "busy";
			rejected.elapsed_s = 0.0;
			result.ok = true;
			result.dialog = rejected;
			Log("client ui_dialog rejected reason=busy");
			return true;
		}

		if (!EnsureDialogHost())
		{
			result.ok = false;
			result.error = DialogHostError();
			return true;
		}

		float timeoutS = 60.0;
		if (command.args.timeout_s > 0.0)
		{
			timeoutS = command.args.timeout_s;
		}

		MCPDialogSpec spec = new MCPDialogSpec();
		spec.kind = command.args.kind;
		spec.title = command.args.title;
		spec.message = command.args.message;
		spec.timeout_s = timeoutS;
		if (command.args.fields)
		{
			spec.fields = command.args.fields;
		}

		MCPJob job = new MCPJob();
		job.id = command.id;
		job.kind = "ui_dialog";
		job.args = command.args;
		job.dialog = new MCPDialogResult();
		job.deadline_s = m_JobRunner.GetElapsedS() + timeoutS + 5.0;
		job.tick_poll_sent = result.tick_poll_sent;
		job.tick_poll_callback = result.tick_poll_callback;
		job.tick_dispatch = result.tick_dispatch;
		m_Dialog.SetResultTarget(job.dialog);
		m_Dialog.SetClock(m_JobRunner);
		float deadlineS = m_JobRunner.GetElapsedS() + timeoutS;
		if (!m_Dialog.Open(spec, deadlineS))
		{
			result.ok = false;
			result.error = DialogHostError();
			return true;
		}

		m_JobRunner.AddJob(job);
		m_DialogJob = job;
		int fieldCount = 0;
		if (command.args.fields)
		{
			fieldCount = command.args.fields.Count();
		}

		Log("client job queued id=" + job.id + " kind=ui_dialog fields=" + fieldCount + " deadline_s=" + job.deadline_s);
		return false;
	}

	protected bool ValidateUiDialogArgs(MCPArgs args)
	{
		if (!args)
		{
			return false;
		}

		if (args.kind != "acknowledge" && args.kind != "confirm" && args.kind != "form")
		{
			return false;
		}

		if (args.title == "")
		{
			return false;
		}

		int fieldCount = 0;
		if (args.fields)
		{
			fieldCount = args.fields.Count();
		}

		if (fieldCount > 6)
		{
			return false;
		}

		if (args.kind == "form" && fieldCount < 1)
		{
			return false;
		}

		if (args.timeout_s != 0.0)
		{
			if (args.timeout_s < 5.0 || args.timeout_s > 240.0 || !IsFiniteFloat(args.timeout_s))
			{
				return false;
			}
		}

		int i = 0;
		while (i < fieldCount)
		{
			MCPDialogField field = args.fields.Get(i);
			if (!field || field.id == "")
			{
				return false;
			}

			i = i + 1;
		}

		return true;
	}

	protected bool EnsureDialogHost()
	{
		if (!m_Dialog)
		{
			m_Dialog = new MCPDialogController();
			m_DialogSink = new MCPClientDialogSink(this);
			m_Dialog.SetSink(m_DialogSink);
			m_Dialog.SetClock(m_JobRunner);
		}

		return m_Dialog.EnsureHost();
	}

	protected string DialogHostError()
	{
		if (m_Dialog)
		{
			string err = m_Dialog.GetLastHostError();
			if (err != "")
			{
				return err;
			}
		}

		return "host_create_failed";
	}

	void AcceptDialogResult(MCPDialogResult dialog)
	{
		if (!dialog)
		{
			return;
		}

		Log("dialog result state=" + dialog.state + " reason=" + dialog.reason);
	}

	// Door cursor and echoed indexes. Called only from the action_use_door gate
	// and the action_hold door gate. Returns false when result.error is set.
	protected bool ApplyDoorSelection(MCPCommand command, MCPResult result, Object targetObj, bool holdCommand, out vector cursorHitPos, out ActionTarget actionTarget)
	{
		cursorHitPos = targetObj.GetPosition();
		actionTarget = null;
		if (holdCommand && !command.args.door_index_set)
		{
			result.ok = false;
			result.error = "bad_args";
			return false;
		}

		// Echo the requested index before any refusal. The int defaults
		// to 0, which is a real door, so an early return would otherwise
		// look like door 0 to the caller.
		int wantedDoor = command.args.door_index;
		result.door_index = wantedDoor;

		Building doorBuilding = Building.Cast(targetObj);
		if (!doorBuilding)
		{
			result.ok = false;
			result.error = "not_a_building";
			return false;
		}

		int doorCount = doorBuilding.GetDoorCount();
		if (wantedDoor < 0 || wantedDoor >= doorCount)
		{
			result.ok = false;
			result.error = "door_out_of_range";
			return false;
		}

		int doorComponent = -1;
		int componentScan = 0;
		while (componentScan < ACTION_USE_DOOR_COMPONENT_CAP && doorComponent < 0)
		{
			if (doorBuilding.GetDoorIndex(componentScan) == wantedDoor)
			{
				doorComponent = componentScan;
			}

			componentScan = componentScan + 1;
		}

		if (doorComponent < 0)
		{
			result.ok = false;
			result.error = "door_component_not_found";
			return false;
		}

		array<string> doorComponentNames = new array<string>();
		doorBuilding.GetActionComponentNameList(doorComponent, doorComponentNames);
		bool doorSelectionFound = false;
		string doorSelection = "";
		int nameScan = 0;
		string doorComponentName = "";
		while (nameScan < doorComponentNames.Count() && !doorSelectionFound)
		{
			doorComponentName = doorComponentNames.Get(nameScan);
			if (doorComponentName.Contains("doorstwin"))
			{
				nameScan = nameScan + 1;
			}
			else
			{
				doorSelection = doorComponentName;
				doorSelectionFound = true;
			}
		}

		if (!doorSelectionFound)
		{
			result.ok = false;
			result.error = "door_component_not_found";
			return false;
		}

		vector doorModelPos = doorBuilding.GetSelectionPositionMS(doorSelection);
		cursorHitPos = doorBuilding.ModelToWorld(doorModelPos);
		actionTarget = new ActionTarget(doorBuilding, null, doorComponent, cursorHitPos, 0);
		result.component_index = doorComponent;
		return true;
	}

	// Component cursor and echoed index. Called only from the action_use_component
	// gate and the action_hold component gate. Returns false when result.error is set.
	protected bool ApplyComponentSelection(MCPCommand command, MCPResult result, Object targetObj, bool holdCommand, out vector cursorHitPos, out ActionTarget actionTarget)
	{
		cursorHitPos = targetObj.GetPosition();
		actionTarget = null;
		if (holdCommand && !command.args.component_index_set)
		{
			result.ok = false;
			result.error = "bad_args";
			return false;
		}

		// Echo before any refusal. 0 is a valid component, so an early
		// return must not look like "component 0" by default alone.
		int wantedComponent = command.args.component_index;
		result.component_index = wantedComponent;
		if (command.args.classname == "" || wantedComponent < 0)
		{
			result.ok = false;
			result.error = "bad_args";
			return false;
		}

		vector suppliedCursor;
		if (!ArrayToVector(command.args.cursor_pos, suppliedCursor))
		{
			result.ok = false;
			result.error = "bad_args";
			return false;
		}

		// One lookup. GetActionComponentNameList returns -1 when the
		// index is not found, 0 for a valid default component, and 1
		// for a valid named component (object.c:197-198). 0 is kept:
		// an empty name list is that default, not a missing component.
		// cursor_pos is the caller's point; the selection centre is
		// not guessed.
		array<string> componentNames = new array<string>();
		int componentState = targetObj.GetActionComponentNameList(wantedComponent, componentNames);
		if (componentState < 0)
		{
			result.ok = false;
			result.error = "component_not_found";
			return false;
		}

		cursorHitPos = suppliedCursor;
		actionTarget = new ActionTarget(targetObj, null, wantedComponent, cursorHitPos, 0);
		return true;
	}

	// 204e: a deploy whose Can was false says why when its hologram is the
	// cause. ActionDeployObject's client condition wants the local player
	// placing (IsPlacingLocal) with a hologram that does not collide
	// (GetHologramLocal().IsColliding()). no_hologram: the player is not
	// placing (ActionTogglePlaceObject starts it). hologram_colliding: the
	// hologram collides, and hologram carries the checks of the five below
	// that refuse it, the projection's position, and min_m and max_m: vanilla
	// floats the hologram unless the camera ray's hit is farther from the
	// player than the projection radius and nearer than twice it (1 m and 2 m
	// under a 1 m radius, 6 m at most), as Hologram.GetProjectionEntityPosition
	// does; that band is restated here, not read. Any other refusal of a
	// deploy, and every refusal of another action, stays condition_failed.
	protected void ApplyDeployRefusal(ActionBase action, PlayerBase player, MCPResult result)
	{
		Hologram hologram;
		Object projection;
		MCPHologram report;
		float radius;

		if (!ActionDeployObject.Cast(action))
		{
			return;
		}

		if (!player.IsPlacingLocal())
		{
			result.error = "no_hologram";
			return;
		}

		hologram = player.GetHologramLocal();
		if (!hologram)
		{
			result.error = "no_hologram";
			return;
		}

		projection = hologram.GetProjectionEntity();
		if (!projection)
		{
			result.error = "no_hologram";
			return;
		}

		if (!hologram.IsColliding())
		{
			return;
		}

		report = new MCPHologram();
		report.checks = new array<string>();
		if (hologram.IsFloating())
		{
			report.checks.Insert("is_floating");
		}

		if (hologram.IsCollidingBBox())
		{
			report.checks.Insert("is_colliding_bbox");
		}

		if (hologram.IsClippingRoof())
		{
			report.checks.Insert("is_clipping_roof");
		}

		if (!hologram.IsBaseViable())
		{
			report.checks.Insert("is_base_viable");
		}

		if (!hologram.HeightPlacementCheck())
		{
			report.checks.Insert("height_placement_check");
		}

		report.pos = new array<float>();
		VectorToArray(projection.GetPosition(), report.pos);
		radius = hologram.GetProjectionRadius();
		report.min_m = radius;
		report.max_m = radius * 2.0;
		if (radius < 1.0)
		{
			report.min_m = 1.0;
			report.max_m = 2.0;
		}

		if (report.max_m > 6.0)
		{
			report.max_m = 6.0;
		}

		result.error = "hologram_colliding";
		result.hologram = report;
	}

	// Starts a user action on the local player. Returns after PerformActionStart;
	// UseAcknowledgment() is true (actionbase.c:1146-1148) so the server still
	// re-evaluates. Waiting here would freeze the sim tick.
	protected bool DispatchActionUse(MCPCommand command, MCPResult result)
	{
		result.started = false;

		bool holdCommand = command.cmd == "action_hold";
		string holdSelector = "";
		if (holdCommand)
		{
			if (!command.args)
			{
				result.ok = false;
				result.error = "bad_args";
				return true;
			}

			holdSelector = command.args.selector;
			if (holdSelector != "world" && holdSelector != "hands" && holdSelector != "self" && holdSelector != "door" && holdSelector != "component")
			{
				result.ok = false;
				result.error = "bad_args";
				return true;
			}

			if (command.args.hold_id == "")
			{
				result.ok = false;
				result.error = "bad_args";
				return true;
			}

			if (!IsFiniteFloat(command.args.hold_timeout_s) || command.args.hold_timeout_s <= 0.0 || command.args.hold_timeout_s > 120.0)
			{
				result.ok = false;
				result.error = "bad_args";
				return true;
			}
		}

		if (!command.args || command.args.action == "")
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}

		PlayerBase player = PlayerBase.Cast(GetGame().GetPlayer());
		if (!player)
		{
			result.ok = false;
			result.error = "no_player";
			return true;
		}

		ActionManagerClient amc = ActionManagerClient.Cast(player.GetActionManager());
		if (!amc)
		{
			result.ok = false;
			result.error = "no_action_manager";
			return true;
		}

		string wantedAction = command.args.action;
		ActionBase action;
		if (ActionManagerBase.m_ActionsArray)
		{
			int actionIndex = 0;
			while (actionIndex < ActionManagerBase.m_ActionsArray.Count() && !action)
			{
				ActionBase candidate = ActionManagerBase.m_ActionsArray.Get(actionIndex);
				if (candidate && candidate.Type().ToString() == wantedAction)
				{
					action = candidate;
				}

				actionIndex = actionIndex + 1;
			}
		}

		if (!action)
		{
			result.ok = false;
			result.error = "action_not_found";
			return true;
		}

		if (holdCommand && !ActionContinuousBase.Cast(action))
		{
			result.ok = false;
			result.error = "not_continuous";
			return true;
		}

		result.action = action.Type().ToString();

		string targetMode;
		if (command.cmd == "action_use_target" || (holdCommand && (holdSelector == "hands" || holdSelector == "self")))
		{
			targetMode = command.args.target;
			if (targetMode != "hands" && targetMode != "self")
			{
				result.ok = false;
				result.error = "bad_args";
				return true;
			}
		}
		else
		{
			if (command.args.target != "" && command.args.target != "world")
			{
				result.ok = false;
				result.error = "bad_args";
				return true;
			}

			targetMode = "world";
		}

		result.target = targetMode;

		ActionTarget actionTarget;
		if (targetMode == "hands")
		{
			ItemBase targetItem = player.GetItemInHands();
			if (!targetItem)
			{
				result.ok = false;
				result.error = "no_item_in_hands";
				return true;
			}

			if (command.args.classname != "" && targetItem.GetType() != command.args.classname)
			{
				result.ok = false;
				result.error = "held_item_mismatch";
				return true;
			}

			ItemBase targetParent = ItemBase.Cast(targetItem.GetHierarchyParent());
			actionTarget = new ActionTarget(targetItem, targetParent, -1, vector.Zero, -1);
			result.classname = targetItem.GetType();
			result.pos_real = new array<float>();
			VectorToArray(targetItem.GetPosition(), result.pos_real);
			result.distance = vector.Distance(player.GetPosition(), targetItem.GetPosition());
		}
		else if (targetMode == "self")
		{
			actionTarget = new ActionTarget(null, null, -1, vector.Zero, -1);
			result.classname = "";
			result.pos_real = new array<float>();
			VectorToArray(player.GetPosition(), result.pos_real);
			result.distance = 0.0;
		}
		else
		{
			vector searchPos;
			if (command.args.pos && command.args.pos.Count() > 0)
			{
				if (!ArrayToVector(command.args.pos, searchPos))
				{
					result.ok = false;
					result.error = "bad_args";
					return true;
				}
			}
			else
			{
				searchPos = player.GetPosition();
			}

			float searchRadius = ACTION_USE_DEFAULT_RADIUS;
			if (command.args.radius > 0.0 && IsFiniteFloat(command.args.radius))
			{
				searchRadius = command.args.radius;
			}

			string classFilter = command.args.classname;
			Object targetObj = FindNearestObjectNearClient(searchPos, searchRadius, classFilter, player);
			if (!targetObj)
			{
				FillTargetSearch(result, searchPos, searchRadius, player);
				result.ok = false;
				result.error = "target_not_found";
				return true;
			}

			// cursorHitPos must be a real point on the target. CCTCursor.Can
			// measures DistanceSq from GetCursorHitPos (cctcursor.c:30-33).
			// ForceTarget writes vector.Zero (actionmanagerclient.c:466), which
			// is ~10 km from the player on Chernarus and always fails.
			// action_use_door replaces the building centre with the component
			// point IsInReach measures (actionbase.c:1196-1206).
			vector cursorHitPos = targetObj.GetPosition();
			if (command.cmd == "action_use_door")
			{
				if (!ApplyDoorSelection(command, result, targetObj, holdCommand, cursorHitPos, actionTarget))
				{
					return true;
				}
			}
			else if (command.cmd == "action_use_component")
			{
				if (!ApplyComponentSelection(command, result, targetObj, holdCommand, cursorHitPos, actionTarget))
				{
					return true;
				}
			}
			else if (command.cmd == "action_hold" && holdSelector == "door")
			{
				if (!ApplyDoorSelection(command, result, targetObj, holdCommand, cursorHitPos, actionTarget))
				{
					return true;
				}
			}
			else if (command.cmd == "action_hold" && holdSelector == "component")
			{
				if (!ApplyComponentSelection(command, result, targetObj, holdCommand, cursorHitPos, actionTarget))
				{
					return true;
				}
			}
			else
			{
				actionTarget = new ActionTarget(targetObj, null, -1, cursorHitPos, 0);
			}

			result.classname = targetObj.GetType();
			result.pos_real = new array<float>();
			VectorToArray(cursorHitPos, result.pos_real);
			result.distance = vector.Distance(player.GetPosition(), cursorHitPos);
		}

		if (amc.GetRunningAction() != null)
		{
			result.ok = false;
			result.error = "action_in_progress";
			return true;
		}

		if (!amc.ActionPossibilityCheck(player.GetCurrentCommandID()))
		{
			result.ok = false;
			result.error = "not_possible";
			return true;
		}

		if (!ScriptInputUserData.CanStoreInputUserData())
		{
			result.ok = false;
			result.error = "input_busy";
			return true;
		}

		// Held item is the ItemBase in the local player's hands; empty hands stay null.
		// ActionInteractBase.UseMainItem() is false (actioninteractbase.c:71-74).
		// CCINone is not empty-hands.
		ItemBase heldItem = player.GetItemInHands();
		if (!action.Can(player, actionTarget, heldItem))
		{
			result.ok = false;
			result.error = "condition_failed";
			ApplyDeployRefusal(action, player, result);
			return true;
		}

#ifndef DAYZ_1_29
		// 1.30 starts an input's action only when CanBeStarted() is true
		// (actionmanagerclient.c:336); ActionStart and PerformActionStart do not
		// ask. 1.29 has no CanBeStarted().
		if (!action.CanBeStarted())
		{
			result.ok = false;
			result.error = "condition_failed";
			return true;
		}
#endif

		if (command.cmd == "action_hold")
		{
			if (amc.MCP_HoldBusy() || MCPHoldControl.IsActive())
			{
				result.ok = false;
				result.error = "action_in_progress";
				return true;
			}

			MCPHoldControl.Begin(amc, player, action, command.args.hold_id, command.args.hold_timeout_s);
			MCPHoldControl.ArmStart(amc, action);
			amc.PerformActionStart(action, actionTarget, heldItem, NULL);
			MCPHoldControl.DisarmStart();
			if (!MCPHoldControl.HasData() && !MCPHoldControl.Ready())
			{
				MCPHoldControl.NoteSetupFailed();
			}

			if (MCPHoldControl.Ready())
			{
				ApplyHoldObservation(result, MCPHoldControl.Take());
				return true;
			}

			MCPJob holdJob = new MCPJob();
			holdJob.id = command.id;
			holdJob.kind = "action_hold";
			holdJob.deadline_s = m_JobRunner.GetElapsedS() + command.args.hold_timeout_s + 8.0;
			holdJob.tick_poll_sent = result.tick_poll_sent;
			holdJob.tick_poll_callback = result.tick_poll_callback;
			holdJob.tick_dispatch = result.tick_dispatch;
			m_ActionHoldCommandId = command.id;
			m_JobRunner.AddJob(holdJob);
			return false;
		}

		MCPHoldControl.ArmStart(amc, action);
		MCPActionUseWatch.Begin(action, actionTarget);
		amc.PerformActionStart(action, actionTarget, heldItem, NULL);
		int starts = MCPActionUseWatch.End();
		// 204e: whether the local player is placing once the call ran, which
		// after ActionTogglePlaceObject says which way the toggle went.
		result.placing = player.IsPlacingLocal();
		MCPHoldControl.DisarmStart();
		// PerformActionStart is void. ActionStart can fail in SetupAction
		// (typically inventory reservation) and return without ctx.Send
		// (actionmanagerclient.c:638-643). GetRunningAction() is null then.
		// 204e: it is null too after a local instant action such as
		// ActionTogglePlaceObject, whose Start and OnActionEnd run inside
		// ActionStart (actionmanagerclient.c:719-721 in 1.30, :677-679 in
		// 1.29). A Start of this action with this target during the call
		// means it ran.
		if (amc.GetRunningAction() == null)
		{
			if (starts > 0)
			{
				result.started = true;
				result.ok = true;
				return true;
			}

			result.started = false;
			result.ok = false;
			result.error = "setup_failed";
			return true;
		}

		result.started = true;
		result.ok = true;
		return true;
	}

	protected bool DispatchActionHold(MCPCommand command, MCPResult result)
	{
		return DispatchActionUse(command, result);
	}

	protected bool DispatchActionHoldCancel(MCPCommand command, MCPResult result)
	{
		result.ok = true;
		result.hold_protocol = 1;
		if (!command.args || command.args.hold_id == "")
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}

		result.hold_id = command.args.hold_id;
		result.matched = MCPHoldControl.Cancel(command.args.hold_id);
		if (!result.matched)
		{
			result.cleanup_complete = true;
			return true;
		}

		result.cleanup_complete = MCPHoldControl.PeekCleanupComplete();
		return true;
	}

	protected void ApplyHoldObservation(MCPResult result, MCPHoldObservation observation)
	{
		result.ok = true;
		result.hold_protocol = 1;
		if (!observation)
		{
			result.end_state = "unknown";
			result.reason = "lost";
			result.started = false;
			result.flag_restored = false;
			result.cleanup_complete = false;
			result.completed_cycles = 0;
			result.cycles_scope = "client_progress";
			result.action_state_known = false;
			result.duration_s = 0;
			return;
		}

		result.hold_id = observation.hold_id;
		result.started = observation.started;
		result.end_state = observation.end_state;
		result.reason = observation.reason;
		result.action_state = observation.action_state;
		result.action_state_known = observation.action_state_known;
		result.duration_s = observation.duration_s;
		result.completed_cycles = observation.completed_cycles;
		result.cycles_scope = observation.cycles_scope;
		result.placed_known = observation.placed_known;
		result.already_placed = observation.already_placed;
		result.flag_restored = observation.flag_restored;
		result.cleanup_complete = observation.cleanup_complete;
		if (m_ActionHoldCommandId == result.id)
		{
			m_ActionHoldCommandId = -1;
		}
	}

	protected void PostActionHoldJob(MCPJob job)
	{
		if (!job)
		{
			return;
		}

		MCPHoldControl.Maintain();
		if (!MCPHoldControl.Ready())
		{
			MCPHoldControl.Shutdown("job_timeout");
		}

		MCPResult result = new MCPResult();
		result.id = job.id;
		result.tick_poll_sent = job.tick_poll_sent;
		result.tick_poll_callback = job.tick_poll_callback;
		result.tick_dispatch = job.tick_dispatch;
		ApplyHoldObservation(result, MCPHoldControl.Take());
		PostResult(result);
	}

	protected Object FindNearestObjectNearClient(vector pos, float radius, string classFilter, Object skip)
	{
		m_ReadyObjects.Clear();
		m_ReadyProxyCargos.Clear();
		GetGame().GetObjectsAtPosition3D(pos, radius, m_ReadyObjects, m_ReadyProxyCargos);

		Object best;
		float bestDist = 0.0;
		int i = 0;
		while (i < m_ReadyObjects.Count())
		{
			Object found = m_ReadyObjects.Get(i);
			if (found && found != skip)
			{
				bool classOk = classFilter == "";
				if (!classOk)
				{
					if (found.GetType() == classFilter)
					{
						classOk = true;
					}
					else if (found.ClassName() == classFilter)
					{
						classOk = true;
					}
				}

				if (classOk)
				{
					float distSq = vector.DistanceSq(pos, found.GetPosition());
					if (!best)
					{
						best = found;
						bestDist = distSq;
					}
					else if (distSq < bestDist)
					{
						best = found;
						bestDist = distSq;
					}
				}
			}

			i = i + 1;
		}

		return best;
	}

	//! b951: capture what FindNearestObjectNearClient saw in m_ReadyObjects
	//! before DispatchActionUse answers target_not_found.
	protected void FillTargetSearch(MCPResult result, vector center, float radius, PlayerBase player)
	{
		MCPActionSearch report = new MCPActionSearch();
		report.center = new array<float>();
		VectorToArray(center, report.center);
		report.player_pos = new array<float>();
		VectorToArray(player.GetPosition(), report.player_pos);
		report.radius = radius;
		report.scanned = 0;
		report.truncated = false;
		report.nearest = new array<ref MCPSearchHit>();

		int i = 0;
		while (i < m_ReadyObjects.Count())
		{
			Object found = m_ReadyObjects.Get(i);
			if (found && found != player)
			{
				report.scanned = report.scanned + 1;
				float dist = vector.Distance(center, found.GetPosition());

				int insertAt = 0;
				while (insertAt < report.nearest.Count())
				{
					MCPSearchHit existing = report.nearest.Get(insertAt);
					if (existing && dist < existing.distance)
					{
						break;
					}

					insertAt = insertAt + 1;
				}

				if (insertAt < ACTION_SEARCH_NEAREST_MAX)
				{
					MCPSearchHit hit = new MCPSearchHit();
					hit.type = found.GetType();
					hit.distance = dist;
					if (insertAt == report.nearest.Count())
					{
						report.nearest.Insert(hit);
					}
					else
					{
						report.nearest.InsertAt(hit, insertAt);
					}

					if (report.nearest.Count() > ACTION_SEARCH_NEAREST_MAX)
					{
						report.nearest.Remove(report.nearest.Count() - 1);
					}
				}
			}

			i = i + 1;
		}

		if (report.scanned > ACTION_SEARCH_NEAREST_MAX)
		{
			report.truncated = true;
		}

		result.target_search = report;
	}

	//! Common UI resolver (DAG v6 UI contract). `root` names a widget that must
	//! be unique in the whole workspace; `path` is then a name resolved inside
	//! that scope. Without `root`, `path` is resolved over the whole workspace,
	//! ScriptView roots included: 0 matches is widget_not_found, 2 or more is
	//! ambiguous_path, and the first homonym is never chosen. Only a request with
	//! both empty keeps the active-menu legacy (ui_tree).
	protected Widget ResolveUiRoot(MCPArgs args, out string error)
	{
		error = "";
		if (!GetGame())
		{
			error = "no_game";
			return null;
		}

		WorkspaceWidget workspace = GetGame().GetWorkspace();
		if (!workspace)
		{
			error = "no_workspace";
			return null;
		}

		string rootName = "";
		string pathName = "";
		if (args)
		{
			rootName = args.root;
			pathName = args.path;
		}

		Widget scope = workspace;
		if (rootName != "")
		{
			string rootError = "";
			scope = ResolveUniqueUiWidget(workspace, rootName, rootError);
			if (!scope)
			{
				error = rootError;
				return null;
			}
			if (pathName == "")
			{
				return scope;
			}
		}

		if (pathName != "")
		{
			string pathError = "";
			Widget named = ResolveUniqueUiWidget(scope, pathName, pathError);
			if (!named)
			{
				error = pathError;
				return null;
			}
			return named;
		}

		UIManager ui = GetGame().GetUIManager();
		if (ui)
		{
			UIScriptedMenu menu = ui.GetMenu();
			if (menu)
			{
				Widget menuRoot = menu.GetLayoutRoot();
				if (menuRoot)
				{
					return menuRoot;
				}
			}
		}

		error = "no_menu";
		return null;
	}

	//! Resolve `name` to exactly one widget under `scope` (scope included).
	//! Zero is widget_not_found, two or more is ambiguous_path; only a single
	//! match is returned, so a homonym can never be picked by walk order.
	protected Widget ResolveUniqueUiWidget(Widget scope, string name, out string error)
	{
		MCPUiNameMatch match = new MCPUiNameMatch();
		CountUiWidgetsNamed(scope, name, match);
		if (match.count == 0)
		{
			error = "widget_not_found";
			return null;
		}
		if (match.count > 1)
		{
			error = "ambiguous_path";
			return null;
		}
		error = "";
		return match.first;
	}

	//! Depth-first count of widgets named `name` under `scope`, scope included.
	//! Stops as soon as two are seen: the resolver only needs 0, 1 or more.
	protected void CountUiWidgetsNamed(Widget scope, string name, MCPUiNameMatch match)
	{
		if (!scope || !match)
		{
			return;
		}
		if (match.count >= 2)
		{
			return;
		}

		if (scope.GetName() == name)
		{
			match.count = match.count + 1;
			if (match.count == 1)
			{
				match.first = scope;
			}
			if (match.count >= 2)
			{
				return;
			}
		}

		Widget child = scope.GetChildren();
		while (child)
		{
			CountUiWidgetsNamed(child, name, match);
			if (match.count >= 2)
			{
				return;
			}
			child = child.GetSibling();
		}
	}

	protected bool UiRequestNamesTarget(MCPArgs args)
	{
		if (!args)
		{
			return false;
		}
		if (args.root != "")
		{
			return true;
		}
		return args.path != "";
	}

	//! Request echo for the core UI verbs, created before anything is resolved
	//! so a verb that fails on its arguments still answers with the envelope:
	//! an empty one is a visible defect, not noise. requested_path and
	//! requested_root are the literal inputs. matched_path is filled only by
	//! FillUiMatchedPath after a unique match and is never copied from the
	//! request; requested_text is set by ui_set_text alone.
	protected void BeginUiRequest(MCPArgs args, MCPResult result)
	{
		if (!result)
		{
			return;
		}
		result.ui_request = new MCPUiRequestEcho();
		if (args)
		{
			result.ui_request.requested_path = args.path;
			result.ui_request.requested_root = args.root;
		}
	}

	protected void FillUiMatchedPath(Widget target, MCPResult result)
	{
		if (!target || !result || !result.ui_request || !GetGame())
		{
			return;
		}
		WorkspaceWidget workspace = GetGame().GetWorkspace();
		if (!workspace)
		{
			return;
		}
		result.ui_request.matched_path = BuildUiMatchedPath(target, workspace);
	}

	//! Canonical identity of a resolved widget (DAG v6): a root-to-leaf walk over
	//! GetParent(), one "/<pct-name>@<ordinal>" segment per node, the name
	//! percent-encoded byte by byte with uppercase hex outside RFC3986 unreserved,
	//! the ordinal 0-based among siblings whose GetName() is byte-identical. The
	//! first segment is always the live workspace name at @0, whatever root the
	//! caller gave. A segment or ordinal the live handles cannot account for
	//! yields "" (no identity) rather than a guessed path.
	protected string BuildUiMatchedPath(Widget target, WorkspaceWidget workspace)
	{
		string path = "";
		string segment = "";
		if (!target || !workspace)
		{
			return "";
		}

		Widget cursor = target;
		while (cursor && cursor != workspace)
		{
			int ordinal = UiSiblingOrdinal(cursor, workspace);
			if (ordinal < 0)
			{
				return "";
			}
			if (!EncodeUiPathSegment(cursor.GetName(), segment))
			{
				return "";
			}
			path = "/" + segment + "@" + ordinal.ToString() + path;
			cursor = cursor.GetParent();
		}

		if (!EncodeUiPathSegment(workspace.GetName(), segment))
		{
			return "";
		}
		return "/" + segment + "@0" + path;
	}

	//! 0-based ordinal of `w` among the children of its parent that share its
	//! byte-exact name. A top-level root that reports no parent has its siblings
	//! read from the workspace. -1 when `w` is not found among them.
	protected int UiSiblingOrdinal(Widget w, WorkspaceWidget workspace)
	{
		if (!w)
		{
			return -1;
		}
		Widget parent = w.GetParent();
		if (!parent)
		{
			parent = workspace;
		}
		if (!parent || parent == w)
		{
			return -1;
		}

		string name = w.GetName();
		int ordinal = 0;
		Widget sibling = parent.GetChildren();
		while (sibling)
		{
			if (sibling == w)
			{
				return ordinal;
			}
			if (sibling.GetName() == name)
			{
				ordinal = ordinal + 1;
			}
			sibling = sibling.GetSibling();
		}

		return -1;
	}

	//! Percent-encode one path segment byte by byte. string.Length and Substring
	//! are byte-based (1_core\proto\enstring.c:199,113; the character forms are
	//! LengthUtf8/SubstringUtf8). Unreserved is RFC3986 ALPHA / DIGIT / "-" "."
	//! "_" "~", so "%", "/" and "@" are always encoded; hex is uppercase. A
	//! negative ToAscii is a sign-extended high byte. A code still outside 0..255
	//! is not a byte: the call returns false and no path is published.
	protected bool EncodeUiPathSegment(string value, out string encoded)
	{
		string hexDigits = "0123456789ABCDEF";
		string character = "";
		int code = 0;
		int highNibble = 0;
		int lowNibble = 0;
		int i = 0;
		encoded = "";
		while (i < value.Length())
		{
			character = value.Substring(i, 1);
			code = character.ToAscii();
			if (code < 0)
			{
				code = code + 256;
			}
			if (code < 0 || code > 255)
			{
				encoded = "";
				return false;
			}
			if (IsUiPathUnreserved(code))
			{
				encoded = encoded + character;
			}
			else
			{
				highNibble = code / 16;
				lowNibble = code - (highNibble * 16);
				encoded = encoded + "%" + hexDigits.Substring(highNibble, 1) + hexDigits.Substring(lowNibble, 1);
			}
			i = i + 1;
		}
		return true;
	}

	protected bool IsUiPathUnreserved(int code)
	{
		if (code >= 65 && code <= 90)
		{
			return true;
		}
		if (code >= 97 && code <= 122)
		{
			return true;
		}
		if (code >= 48 && code <= 57)
		{
			return true;
		}
		if (code == 45 || code == 46 || code == 95 || code == 126)
		{
			return true;
		}
		return false;
	}

	protected void FillUiNode(Widget w, MCPUiNode node)
	{
		if (!w || !node)
		{
			return;
		}

		node.name = w.GetName();
		node.type = w.GetTypeName();
		node.user_id = w.GetUserID();
		node.visible = w.IsVisible();
		node.visible_hierarchy = w.IsVisibleHierarchy();
		node.disabled = false;
		int flags = w.GetFlags();
		if (flags & WidgetFlags.DISABLED)
		{
			node.disabled = true;
		}
		node.ignore_pointer = false;
		if (flags & WidgetFlags.IGNOREPOINTER)
		{
			node.ignore_pointer = true;
		}
		node.color = w.GetColor();
		float sx;
		float sy;
		float sw;
		float sh;
		w.GetScreenPos(sx, sy);
		w.GetScreenSize(sw, sh);
		node.screen_x = sx;
		node.screen_y = sy;
		node.screen_w = sw;
		node.screen_h = sh;
		node.text_readable = false;
		node.text = "";

		EditBoxWidget editBox = EditBoxWidget.Cast(w);
		if (editBox)
		{
			node.text = editBox.GetText();
			node.text_readable = true;
			return;
		}

		MultilineEditBoxWidget multi = MultilineEditBoxWidget.Cast(w);
		if (multi)
		{
			string multiText;
			multi.GetText(multiText);
			node.text = multiText;
			node.text_readable = true;
			return;
		}

		ButtonWidget btn = ButtonWidget.Cast(w);
		if (btn)
		{
			string btnText;
			btn.GetText(btnText);
			node.text = btnText;
			node.text_readable = true;
		}
	}

	protected void CollectUiNodes(Widget w, MCPUiSnapshot snap, int limit)
	{
		if (!w)
		{
			return;
		}
		if (!snap)
		{
			return;
		}
		if (!snap.nodes)
		{
			return;
		}
		if (snap.nodes.Count() >= limit)
		{
			return;
		}

		MCPUiNode node = new MCPUiNode();
		FillUiNode(w, node);
		snap.nodes.Insert(node);

		Widget child = w.GetChildren();
		while (child)
		{
			CollectUiNodes(child, snap, limit);
			if (snap.nodes.Count() >= limit)
			{
				return;
			}
			child = child.GetSibling();
		}
	}

	//! Direct mode's lookup: the shared walk with OnClick at (0, 0) and no
	//! bubbling, so the first handler found ends it whatever it returns. Returns
	//! whether that handler CONSUMED the click, not whether one was found:
	//! ScriptedWidgetEventHandler.OnClick reports that in its return value
	//! (1_core\proto\enwidgets.c:658). handlerName names the handler found and
	//! stays empty when there was none, so the caller can tell an absent handler
	//! from a declining one.
	protected bool InvokeUiClick(Widget target, int mouseButton, out string handlerName)
	{
		MCPUiClickPhase click = new MCPUiClickPhase();
		InvokeUiHandler(target, "OnClick", 0, 0, mouseButton, false, click);
		handlerName = click.handler;
		return click.consumed;
	}

	//! The handler walk of ui_click, one event per call. From target up through
	//! its parents, each widget offers its script handler (GetScript), then its
	//! user-data handler (GetUserData); the active menu comes last. Each one is
	//! handed `method` (OnClick, OnMouseButtonDown or OnMouseButtonUp) with
	//! (target, x, y, mouseButton) by DeliverUiEvent or DeliverUiMenuEvent.
	//! Without bubble the first handler that receives the event ends the walk
	//! whatever it returns; with bubble one that returns false passes it on to
	//! the next, and the first that returns true ends it. Every receiver is
	//! booked in `walk` (NoteUiHandler).
	protected void InvokeUiHandler(Widget target, string method, int x, int y, int mouseButton, bool bubble, MCPUiClickPhase walk)
	{
		if (!GetGame())
		{
			return;
		}
		// An earlier phase may have unlinked the target: this one has no receiver.
		if (!target)
		{
			return;
		}

		bool consumed = false;
		Widget cursor = target;
		while (cursor)
		{
			Class scriptInst;
			cursor.GetScript(scriptInst);
			if (scriptInst)
			{
				string scriptName = scriptInst.ClassName();
				if (DeliverUiEvent(scriptInst, method, target, x, y, mouseButton, consumed))
				{
					NoteUiHandler(walk, scriptName, consumed);
					if (consumed || !bubble)
					{
						return;
					}
				}
			}
			// A handler that declined may have unlinked the target. cursor is the
			// target or one of its ancestors, so it cannot outlive the target.
			if (!target)
			{
				return;
			}

			Class userInst;
			cursor.GetUserData(userInst);
			if (userInst)
			{
				string userName = userInst.ClassName();
				if (DeliverUiEvent(userInst, method, target, x, y, mouseButton, consumed))
				{
					NoteUiHandler(walk, userName, consumed);
					if (consumed || !bubble)
					{
						return;
					}
				}
			}
			if (!target)
			{
				return;
			}

			cursor = cursor.GetParent();
		}

		UIManager ui = GetGame().GetUIManager();
		if (ui)
		{
			UIScriptedMenu menu = ui.GetMenu();
			if (menu)
			{
				string menuName = menu.ClassName();
				if (DeliverUiMenuEvent(menu, method, target, x, y, mouseButton, consumed))
				{
					NoteUiHandler(walk, menuName, consumed);
				}
			}
		}
	}

	//! Hands one walk candidate the event. A ScriptedWidgetEventHandler gets the
	//! typed call (1_core\proto\enwidgets.c:658,668-669); any other instance, a
	//! Dabs ScriptView for one, gets CallFunctionParams with the same method and
	//! arguments. Returns false when the instance has no such method, which the
	//! walk treats as an empty slot; consumed is the handler's return.
	protected bool DeliverUiEvent(Class inst, string method, Widget target, int x, int y, int mouseButton, out bool consumed)
	{
		consumed = false;
		ScriptedWidgetEventHandler handler = ScriptedWidgetEventHandler.Cast(inst);
		if (handler)
		{
			if (method == "OnMouseButtonDown")
			{
				consumed = handler.OnMouseButtonDown(target, x, y, mouseButton);
				return true;
			}
			if (method == "OnMouseButtonUp")
			{
				consumed = handler.OnMouseButtonUp(target, x, y, mouseButton);
				return true;
			}
			if (method == "OnClick")
			{
				consumed = handler.OnClick(target, x, y, mouseButton);
				return true;
			}
			return false;
		}

		bool reflected = false;
		int called = g_Game.GameScript.CallFunctionParams(inst, method, reflected, new Param4<Widget, int, int, int>(target, x, y, mouseButton));
		if (!called)
		{
			return false;
		}

		consumed = reflected;
		return true;
	}

	//! The active menu's turn. UIScriptedMenu is not a
	//! ScriptedWidgetEventHandler: it declares the three events itself
	//! (3_game\tools\uiscriptedmenu.c:238,373,388) and gets the typed call.
	protected bool DeliverUiMenuEvent(UIScriptedMenu menu, string method, Widget target, int x, int y, int mouseButton, out bool consumed)
	{
		consumed = false;
		if (method == "OnMouseButtonDown")
		{
			consumed = menu.OnMouseButtonDown(target, x, y, mouseButton);
			return true;
		}
		if (method == "OnMouseButtonUp")
		{
			consumed = menu.OnMouseButtonUp(target, x, y, mouseButton);
			return true;
		}
		if (method == "OnClick")
		{
			consumed = menu.OnClick(target, x, y, mouseButton);
			return true;
		}
		return false;
	}

	//! Books one receiver of a walk. The first one names the event until one
	//! consumes it, so handler is the consumer when there is one; received
	//! counts them.
	protected void NoteUiHandler(MCPUiClickPhase walk, string handlerName, bool consumed)
	{
		walk.received = walk.received + 1;
		if (walk.received == 1 || consumed)
		{
			walk.handler = handlerName;
		}
		if (consumed)
		{
			walk.consumed = true;
		}
	}

	override bool MCP_ProcessJob(MCPJob job)
	{
		if (!job)
		{
			return false;
		}

		if (job.kind == "lease_close")
		{
			return LeaseCloseCensusSettled(BuildLeaseCloseCensus(job.args));
		}

		if (job.kind == "camera_set")
		{
			return ProcessCameraSetJob(job);
		}
		else if (job.kind == "vehicle_get_in")
		{
			return ProcessVehicleGetInClientJob(job);
		}
		else if (job.kind == "ui_dialog")
		{
			if (m_Dialog)
			{
				m_Dialog.Tick(m_JobRunner.GetElapsedS());
			}

			return false;
		}
		else if (job.kind == "weapon_action")
		{
			return ProcessWeaponActionJob(job);
		}
		else if (job.kind == "restore_gameplay")
		{
			// Done once OnTick has finished the camera handoff (TickCameraHandoff).
			return !m_CameraHandoffPending;
		}
		else if (job.kind == "camera_path_release")
		{
			// The same wait as restore_gameplay (Sol P2, 263t2).
			return !m_CameraHandoffPending;
		}
		else if (job.kind == "input_trigger")
		{
			return ProcessInputTriggerJob(job);
		}
		else if (job.kind == "input_override")
		{
			return ProcessInputOverrideJob(job);
		}
		else if (job.kind == "player_move")
		{
			return ProcessPlayerMoveJob(job);
		}
		else if (job.kind == "player_look_at")
		{
			return ProcessPlayerLookAtJob(job);
		}
		else if (job.kind == "player_view_set")
		{
			return ProcessPlayerViewSetJob(job);
		}
		else if (job.kind == "ui_pause")
		{
			return ProcessUiPauseJob(job);
		}
		else if (job.kind == "ui_menu")
		{
			return ProcessUiMenuJob(job);
		}
		else if (job.kind == "ui_map")
		{
			return ProcessUiMapJob(job);
		}
		else if (job.kind == "dev_free_camera_set")
		{
			return ProcessDevFreeCameraJob(job);
		}
		else if (job.kind == "actor_emote")
		{
			return ProcessActorEmoteJob(job);
		}
		else if (job.kind == "action_hold")
		{
			MCPHoldControl.Maintain();
			return MCPHoldControl.Ready();
		}

		return false;
	}

	// One frame of the playing path: its clock moves by this frame's
	// timeslice and the camera takes the pose at that time. A path is
	// aborted, not moved, when its camera is no longer the bridge's (a
	// camera_set, a restore, a release), when the engine no longer reports
	// that camera active (camera_get makes the same IsActive check), or when
	// the FreeDebugCamera singleton reports active: vanilla's developer free
	// camera turns that singleton on from outside the bridge and leaves
	// m_ActiveCam as it is (developerfreecamera.c:36-40, GetInstance at
	// camera.c:84-90), and Camera.SetActive and IsActive (camera.c:45, :61)
	// promise no exclusivity, so the path's camera may still read active.
	// The same lines in 1.29 and 1.30. The bridge's own free camera is never
	// on while a path plays: a camera_set and a restore stop the path first.
	// Neither IsActive is read before the second OnTick after the play's
	// dispatch (m_Tick counts OnTick calls, made once a frame from
	// MissionGameplay.OnUpdate): those lines do not say when a SetActive shows
	// in IsActive, here the play's SetActive(true) on its camera and
	// SetActive(false) on a free camera left on, and a play dispatched from the
	// poll callback ahead of OnTick shares the first OnTick's frame with them.
	// The second OnTick comes a full frame later. The first still moves the path.
	protected void TickCameraPath(float timeslice)
	{
		FreeDebugCamera freeCam;
		MCPResult result;
		if (!m_CameraPath || !m_CameraPath.IsPlaying())
		{
			return;
		}
		if (!m_CameraPathCam || m_ActiveCam != m_CameraPathCam)
		{
			StopCameraPath();
			return;
		}
		if (m_Tick > m_CameraPathPlayTick + 1)
		{
			if (!m_CameraPathCam.IsActive())
			{
				StopCameraPath();
				return;
			}
			freeCam = FreeDebugCamera.GetInstance();
			if (freeCam && freeCam.IsActive())
			{
				StopCameraPath();
				return;
			}
		}

		m_CameraPath.Advance(timeslice);
		m_CameraPath.Apply(m_CameraPathCam);
		if (!m_CameraPath.IsPlaying())
		{
			// Keep the terminal path report, but relinquish camera ownership.
			// The original play id also settles loopback lease cleanup, even
			// if the immediate playing reply has already been consumed.
			result = new MCPResult();
			result.id = m_CameraPathCommandId;
			result.ok = true;
			result.camera_path = new MCPCameraPathState();
			m_CameraPath.Fill(result.camera_path);
			result.camera_path.command_id = m_CameraPathCommandId;
			m_CameraPathCommandId = 0;
			m_CameraPathCam = null;
			ReleaseCamera();
			RestoreGameplay();
			PostResult(result);
		}
	}

	// Ends a playing path as aborted where its camera stands now; a finished,
	// aborted or idle path keeps its state. The camera stays as it is: it is
	// m_ActiveCam, which camera_set and restore_gameplay release as usual.
	protected void StopCameraPath()
	{
		if (m_CameraPath)
		{
			m_CameraPath.Abort();
		}
		m_CameraPathCam = null;
	}

	// A hold answers once its move is released. MaintainFromTick runs before
	// the job runner in OnTick, so the answer leaves on the release tick. Only
	// hold_s or the arrival completes a hold; anything else is aborted.
	protected bool ProcessPlayerMoveJob(MCPJob job)
	{
		string releasedBy;
		if (!job.player_move)
		{
			job.error = "bad_args";
			return true;
		}
		if (!MCPPlayerMoveControl.WasReleased(job.generation))
		{
			return false;
		}
		FillPlayerMoveRelease(job.player_move);
		releasedBy = job.player_move.released_by;
		if (releasedBy != "hold" && releasedBy != "arrived")
		{
			job.error = "aborted";
		}
		return true;
	}

	// A click or hold answers once its key is released. MaintainFromTick runs
	// before the job runner in OnTick, so the answer leaves on the release
	// tick. A release by anything but the phase itself is aborted.
	protected bool ProcessInputTriggerJob(MCPJob job)
	{
		if (!job.input_trigger)
		{
			job.error = "bad_args";
			return true;
		}
		if (!MCPInputTriggerControl.WasReleased(job.generation))
		{
			return false;
		}
		FillInputTriggerRelease(job.input_trigger);
		if (job.input_trigger.released_by != "phase")
		{
			job.error = "aborted";
		}
		return true;
	}

	// A press answers once its first readings exist and stays held; a hold and
	// a click answer once released, with the readings taken on the release
	// tick before the release. A release by anything but the phase is aborted,
	// and so is a press a later press replaced before it answered.
	protected bool ProcessInputOverrideJob(MCPJob job)
	{
		string releasedBy;
		if (!job.input_trigger)
		{
			job.error = "bad_args";
			return true;
		}
		if (MCPInputOverrideControl.WasReleased(job.generation))
		{
			FillInputOverrideRelease(job.input_trigger);
			if (MCPInputOverrideControl.ReadingsFor(job.generation))
			{
				CopyInputOverrideReadings(job.input_trigger);
			}
			releasedBy = job.input_trigger.released_by;
			if (releasedBy != "phase")
			{
				job.error = "aborted";
			}
			return true;
		}
		if (job.generation != MCPInputOverrideControl.Generation())
		{
			job.error = "aborted";
			return true;
		}
		if (job.input_trigger.phase == "press" && MCPInputOverrideControl.ReadingsFor(job.generation))
		{
			CopyInputOverrideReadings(job.input_trigger);
			return true;
		}
		return false;
	}

	// Posted one command tick after the override, so the numbers are what
	// the engine read, not what this call asked for.
	protected bool ProcessWeaponActionJob(MCPJob job)
	{
		string verb;
		string abort;
		PlayerBase player;
		HumanInputController hic;
		HumanCommandWeapons hcw;
		vector change;
		if (!job.weapon_action)
		{
			job.error = "bad_args";
			return true;
		}
		verb = job.weapon_action.verb;
		if (job.generation != MCPWeaponControl.Generation(verb))
		{
			abort = MCPWeaponControl.Abort(verb);
			if (abort == "")
			{
				abort = "superseded";
			}
			job.error = abort;
			return true;
		}
		if (MCPWeaponControl.SimTick() <= job.sim_seen)
		{
			return false;
		}
		player = PlayerBase.Cast(GetGame().GetPlayer());
		if (!player)
		{
			job.error = "no_player";
			return true;
		}
		if (verb == "weapon_raise")
		{
			job.weapon_action.raised = player.IsRaised();
			hic = player.GetInputController();
			if (hic)
			{
				job.weapon_action.input_raised = hic.IsWeaponRaised();
			}
			job.weapon_action.expires_at = MCPWeaponControl.RaiseDeadlineS();
			return true;
		}
		if (verb == "weapon_aim")
		{
			hcw = player.GetCommandModifier_Weapons();
			hic = player.GetInputController();
			if (!hcw)
			{
				job.error = "aim_unreadable";
				return true;
			}
			if (!hic)
			{
				job.error = "aim_unreadable";
				return true;
			}
			job.weapon_action.aim_lr_after = hcw.GetBaseAimingAngleLR();
			job.weapon_action.aim_ud_after = hcw.GetBaseAimingAngleUD();
			change = hic.GetAimChange();
			job.weapon_action.aim_change_0 = change[0];
			job.weapon_action.aim_change_1 = change[1];
			job.weapon_action.aim_change_2 = change[2];
			return true;
		}
		if (verb == "weapon_fire")
		{
			job.weapon_action.accepted = MCPWeaponControl.FireAccepted();
			job.weapon_action.SetFireReason(MCPWeaponControl.FireReason());
			return true;
		}
		if (verb == "weapon_sights")
		{
			job.weapon_action.ironsights = player.IsInIronsights();
			job.weapon_action.optics = player.IsInOptics();
			return true;
		}
		job.error = "unknown_command";
		return true;
	}

	override bool MCP_IsJobReady(MCPJob job)
	{
		if (job && job.kind == "ui_dialog" && job.dialog && job.dialog.state != "")
		{
			return true;
		}

		if (job && job.kind == "client_perf")
		{
			return IsClientPerfReady(job);
		}

		return false;
	}

	// client_perf: measures client frame rate over window_s seconds in a
	// read-only job timed by GetTickTime; no FPS API is queried.
	protected bool DispatchClientPerf(MCPCommand command, MCPResult result)
	{
		MCPJob job;
		if (!command.args || !IsFiniteFloat(command.args.window_s) || command.args.window_s < CLIENT_PERF_WINDOW_MIN_S || command.args.window_s > CLIENT_PERF_WINDOW_MAX_S)
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}

		// One measurement at a time: each running job counts as outstanding
		// work, and enough of them would stop the poll that brings a
		// lease_close_client.
		if (m_JobRunner.CountOfKind("client_perf") > 0)
		{
			result.ok = false;
			result.error = "busy";
			return true;
		}

		job = new MCPJob();
		job.id = command.id;
		job.kind = "client_perf";
		job.args = command.args;
		job.sample_s_target = command.args.window_s;
		job.deadline_s = m_JobRunner.GetElapsedS() + command.args.window_s + CLIENT_PERF_JOB_SLACK_S;
		job.tick_poll_sent = result.tick_poll_sent;
		job.tick_poll_callback = result.tick_poll_callback;
		job.tick_dispatch = result.tick_dispatch;
		m_JobRunner.AddJob(job);

		Log("job queued id=" + job.id + " kind=client_perf window_s=" + job.sample_s_target + " deadline_s=" + job.deadline_s);
		return false;
	}

	// One call per client frame: m_JobRunner.Tick runs from OnTick ahead of the
	// poll gate. Same O(1), allocation-free GetTickTime algorithm as
	// MCPBridge.IsServerPerfReady; partial last seconds are dropped.
	protected bool IsClientPerfReady(MCPJob job)
	{
		float now = GetGame().GetTickTime();
		float elapsed;
		int second;

		if (job.phase == 0)
		{
			job.sample_start_s = now;
			job.perf_second_frames = 1;
			job.phase = 1;
			return false;
		}

		elapsed = now - job.sample_start_s;
		second = Math.Floor(elapsed);
		while (job.perf_second < second && job.perf_second + 1 <= job.sample_s_target)
		{
			if (job.perf_whole_seconds == 0 || job.perf_second_frames < job.perf_min_frames)
			{
				job.perf_min_frames = job.perf_second_frames;
			}

			job.perf_whole_seconds = job.perf_whole_seconds + 1;
			job.perf_second = job.perf_second + 1;
			job.perf_second_frames = 0;
		}

		job.perf_frames = job.perf_frames + 1;
		job.perf_second_frames = job.perf_second_frames + 1;
		job.perf_measured_s = elapsed;
		return elapsed >= job.sample_s_target;
	}

	// After the window. insufficient_samples when no whole second closed or
	// fewer than 2 frames were counted; avg_fps and min_fps are left unwritten
	// and dropped by the tool. No entity counts are populated on the client.
	protected void PostClientPerfSuccess(MCPJob job)
	{
		MCPResult result = new MCPResult();
		float frames = job.perf_frames;
		result.id = job.id;
		result.tick_poll_sent = job.tick_poll_sent;
		result.tick_poll_callback = job.tick_poll_callback;
		result.tick_dispatch = job.tick_dispatch;
		result.insufficient_samples = (job.perf_whole_seconds == 0 || job.perf_frames < 2);
		if (!result.insufficient_samples)
		{
			result.avg_fps = frames / job.perf_measured_s;
			result.min_fps = job.perf_min_frames;
		}

		result.ok = true;
		PostResult(result);
	}

	// DispatchCameraSet applied the camera and queued this job in SETTLE; the
	// job only waits out the settle and hands the report to MCP_PostJobSuccess.
	// It reads nothing and does not end before the second OnTick after the
	// dispatch (job.tick_dispatch is the dispatch's m_Tick), a full frame after
	// the apply's SetActive, as TickCameraPath waits for a play's: an earlier
	// CameraReadError could read the camera inactive and report the player view.
	protected bool ProcessCameraSetJob(MCPJob job)
	{
		if (job.phase == CAMERA_PHASE_SETTLE)
		{
			if (m_Tick <= job.tick_dispatch + 1)
			{
				return false;
			}
			// Time-only settle. Camera.IsInterpolationComplete / GetCurrentFOV
			// walk the same native camera object as GetCurrentCamera (SUB_BRZ
			// 2026-09-08) and have frozen the client render after camera_set
			// (f47b). REPORT still snapshots m_ActiveCam or the player view.
			// Seated apply/observe still needs the wall-time settle: the generic
			// CameraReadError reject is not a settle abort (Sol APROBAR_CONTRATO).
			if (CameraReadError() != "")
			{
				PlayerBase settlePlayer = PlayerBase.Cast(GetGame().GetPlayer());
				if (!ResolveLiveSeatedTransport(settlePlayer))
				{
					job.phase = CAMERA_PHASE_REPORT;
					return true;
				}
			}
			float elapsed = m_JobRunner.GetElapsedS() - job.sample_start_s;
			if (elapsed >= job.sample_s_target)
			{
				job.phase = CAMERA_PHASE_REPORT;
				return true;
			}

			return false;
		}

		return true;
	}

	protected Transport FindTransportNearClient(vector pos)
	{
		m_ReadyObjects.Clear();
		m_ReadyProxyCargos.Clear();
		GetGame().GetObjectsAtPosition3D(pos, DRIVE_CLIENT_SEARCH_RADIUS, m_ReadyObjects, m_ReadyProxyCargos);

		Transport best;
		float bestDist = 0.0;
		int i = 0;
		while (i < m_ReadyObjects.Count())
		{
			Object found = m_ReadyObjects.Get(i);
			Transport vehicle = Transport.Cast(found);
			if (vehicle)
			{
				float distSq = vector.DistanceSq(pos, vehicle.GetPosition());
				if (!best)
				{
					best = vehicle;
					bestDist = distSq;
				}
				else if (distSq < bestDist)
				{
					best = vehicle;
					bestDist = distSq;
				}
			}

			i = i + 1;
		}

		return best;
	}

	// fb-20260822-191204-1b40: engine_set and vehicle_control act only on a car
	// the local player drives and whose simulation this client owns, as
	// vehicle_trace start requires. Seat: HumanCommandVehicle.GetVehicleSeat
	// (human.c:696); vehicle_get_in_client already demands VEHICLESEAT_DRIVER
	// for crew position 0 of a car. Owner: Pawn.IsOwner, true when "simulated by
	// the owner" (pawn.c:193-194); vanilla hands a car to its driver's identity
	// in PlayerBase.OnVehicleSeatDriverEnter (playerbase.c:4266-4281). On a
	// refusal it returns null and error names the first check that failed:
	// not_seated (no player or no vehicle command), then not_a_car (seated in a
	// Transport that is not a CarScript, such as a vanilla boat), then
	// not_driver, then not_owner.
	protected CarScript ResolveOwnedCar(out string error)
	{
		error = "";
		PlayerBase player = PlayerBase.Cast(GetGame().GetPlayer());
		if (!player)
		{
			error = "not_seated";
			return null;
		}

		HumanCommandVehicle vehicleCommand = player.GetCommand_Vehicle();
		if (!vehicleCommand)
		{
			error = "not_seated";
			return null;
		}

		CarScript car = CarScript.Cast(vehicleCommand.GetTransport());
		if (!car)
		{
			error = "not_a_car";
			return null;
		}

		if (vehicleCommand.GetVehicleSeat() != DayZPlayerConstants.VEHICLESEAT_DRIVER)
		{
			error = "not_driver";
			return null;
		}

		if (!car.IsOwner())
		{
			error = "not_owner";
			return null;
		}

		return car;
	}

	// fb-20261127-181405-b95f: the motorbike counterpart of ResolveOwnedCar, with
	// the same refusal codes in the same order. A motorbike reads
	// VEHICLESEAT_DRIVER for every seat (MotorbikeScript.GetSeatAnimationType,
	// motorbikescript.c:449-452) and its config marks both crew positions as
	// drivers, so the driver is crew position 0 (Transport.CrewMemberIndex,
	// transport.c:186), the config's Driver class.
	protected MotorbikeScript ResolveOwnedMotorbike(out string error)
	{
		error = "";
		PlayerBase player = PlayerBase.Cast(GetGame().GetPlayer());
		if (!player)
		{
			error = "not_seated";
			return null;
		}

		HumanCommandVehicle vehicleCommand = player.GetCommand_Vehicle();
		if (!vehicleCommand)
		{
			error = "not_seated";
			return null;
		}

		MotorbikeScript bike = MotorbikeScript.Cast(vehicleCommand.GetTransport());
		if (!bike)
		{
			error = "not_a_car";
			return null;
		}

		if (bike.CrewMemberIndex(player) != 0)
		{
			error = "not_driver";
			return null;
		}

		if (!bike.IsOwner())
		{
			error = "not_owner";
			return null;
		}

		return bike;
	}

	protected bool ProcessVehicleGetInClientJob(MCPJob job)
	{
		if (job.phase == DRIVE_CLIENT_PHASE_PREP)
		{
			return ProcessVehicleGetInClientPrep(job);
		}
		else if (job.phase == DRIVE_CLIENT_PHASE_REPORT)
		{
			return true;
		}

		job.error = "bad_get_in_phase";
		return true;
	}

	protected Transport SelectVehicleGetInTransport(MCPJob job, vector pos, string expectedType)
	{
		Transport selected;
		Transport vehicle;
		Object found;
		int i;
		int matches;

		if (!job)
		{
			return null;
		}

		if (expectedType == "")
		{
			selected = FindTransportNearClient(pos);
			if (!selected)
			{
				job.error = "no_vehicle";
			}
			return selected;
		}

		m_ReadyObjects.Clear();
		m_ReadyProxyCargos.Clear();
		GetGame().GetObjectsAtPosition3D(pos, DRIVE_CLIENT_SEARCH_RADIUS, m_ReadyObjects, m_ReadyProxyCargos);

		selected = null;
		matches = 0;
		i = 0;
		while (i < m_ReadyObjects.Count())
		{
			found = m_ReadyObjects.Get(i);
			vehicle = Transport.Cast(found);
			if (vehicle && vehicle.GetType() == expectedType)
			{
				matches = matches + 1;
				selected = vehicle;
			}

			i = i + 1;
		}

		if (matches == 0)
		{
			job.error = "no_vehicle";
			return null;
		}

		if (matches != 1)
		{
			job.error = "bad_args";
			return null;
		}

		return selected;
	}

	protected bool ProcessVehicleGetInClientPrep(MCPJob job)
	{
		PlayerBase player;
		HumanCommandVehicle vehicleCommand;
		vector seatPos;
		Transport foundCar;
		Transport observed;
		int seatIndex;
		int seatAnim;
		int crewSize;
		int crewIndex;
		string expectedType;
		HumanCommandVehicle started;
		CarScript car;

		player = PlayerBase.Cast(GetGame().GetPlayer());
		if (!player)
		{
			job.error = "no_player";
			return true;
		}

		if (!job.sim_restored)
		{
			RestoreGameplay();
			job.sim_restored = true;
		}

		seatIndex = 0;
		expectedType = "";
		if (job.args)
		{
			seatIndex = job.args.seat;
			expectedType = job.args.type;
		}

		if (seatIndex < 0 || seatIndex > 63)
		{
			job.error = "bad_args";
			return true;
		}

		foundCar = Transport.Cast(job.subject);
		if (!foundCar)
		{
			if (!job.args || !ArrayToVector(job.args.pos, seatPos))
			{
				job.error = "no_pos";
				return true;
			}

			foundCar = SelectVehicleGetInTransport(job, seatPos, expectedType);
			if (!foundCar)
			{
				if (job.error == "")
				{
					job.error = "no_vehicle";
				}
				return true;
			}

			crewSize = foundCar.CrewSize();
			if (seatIndex >= crewSize)
			{
				job.error = "bad_args";
				return true;
			}

			job.subject = foundCar;
		}

		vehicleCommand = player.GetCommand_Vehicle();
		if (!vehicleCommand)
		{
			if (!job.seat_attempted)
			{
				seatAnim = foundCar.GetSeatAnimationType(seatIndex);
				started = player.StartCommand_Vehicle(foundCar, seatIndex, seatAnim);
				if (!started)
				{
					job.error = "seat_failed";
					return true;
				}

				started.SetVehicleType(foundCar.GetAnimInstance());
				job.seat_attempted = true;
			}

			if (m_JobRunner.GetElapsedS() > job.prep_deadline_s)
			{
				job.error = "not_seated";
				return true;
			}

			return false;
		}

		if (vehicleCommand.IsGettingIn())
		{
			if (m_JobRunner.GetElapsedS() > job.prep_deadline_s)
			{
				job.error = "not_seated";
				return true;
			}

			return false;
		}

		observed = vehicleCommand.GetTransport();
		if (!observed)
		{
			job.error = "no_vehicle";
			return true;
		}

		if (!job.subject || observed != job.subject)
		{
			job.error = "not_seated";
			return true;
		}

		crewIndex = observed.CrewMemberIndex(player);
		if (crewIndex != seatIndex)
		{
			job.error = "not_seated";
			return true;
		}

		job.subject = observed;
		car = CarScript.Cast(observed);
		if (seatIndex == 0 && car)
		{
			if (vehicleCommand.GetVehicleSeat() != DayZPlayerConstants.VEHICLESEAT_DRIVER)
			{
				job.error = "not_seated";
				return true;
			}

			if (!job.fixture_attempted)
			{
				if (!IsDriveClientVehicleFixtureReady(car))
				{
					// NOTA: OnDebugSpawn client-side es el conditioning dev (DIAG) del coche de test.
					car.OnDebugSpawn();
				}

				job.fixture_attempted = true;
			}

			if (IsDriveClientVehicleFixtureReady(car))
			{
				job.vehicle_fixture_ready = true;
				CaptureDriveProbeClientOwnership(job, car);
				job.phase = DRIVE_CLIENT_PHASE_REPORT;
				return true;
			}

			if (m_JobRunner.GetElapsedS() > job.prep_deadline_s)
			{
				job.vehicle_fixture_ready = false;
				CaptureDriveProbeClientOwnership(job, car);
				job.phase = DRIVE_CLIENT_PHASE_REPORT;
				return true;
			}

			return false;
		}

		job.phase = DRIVE_CLIENT_PHASE_REPORT;
		return true;
	}

	protected string VehicleGetInSeatToken(int vehicleSeat)
	{
		if (vehicleSeat == DayZPlayerConstants.VEHICLESEAT_DRIVER)
		{
			return "driver";
		}
		else if (vehicleSeat == DayZPlayerConstants.VEHICLESEAT_CODRIVER)
		{
			return "codriver";
		}
		else if (vehicleSeat == DayZPlayerConstants.VEHICLESEAT_PASSENGER_L)
		{
			return "passenger_left";
		}
		else if (vehicleSeat == DayZPlayerConstants.VEHICLESEAT_PASSENGER_R)
		{
			return "passenger_right";
		}

		return "unknown";
	}

	protected bool ProcessDriveProbeClientPrep(MCPJob job)
	{
		PlayerBase player = PlayerBase.Cast(GetGame().GetPlayer());
		if (!player)
		{
			job.error = "no_player";
			return true;
		}

		if (!job.sim_restored)
		{
			RestoreGameplay();
			job.sim_restored = true;
		}

		HumanCommandVehicle vehicleCommand = player.GetCommand_Vehicle();
		if (!vehicleCommand)
		{
			if (!job.seat_attempted)
			{
				vector seatPos;
				if (!job.args || !ArrayToVector(job.args.pos, seatPos))
				{
					job.error = "no_pos";
					return true;
				}

				Transport foundCar = FindTransportNearClient(seatPos);
				if (!foundCar)
				{
					job.error = "no_vehicle";
					return true;
				}

				int seatAnim = foundCar.GetSeatAnimationType(0);
				HumanCommandVehicle started = player.StartCommand_Vehicle(foundCar, 0, seatAnim);
				if (!started)
				{
					job.error = "seat_failed";
					return true;
				}

				started.SetVehicleType(foundCar.GetAnimInstance());
				job.seat_attempted = true;
			}

			if (m_JobRunner.GetElapsedS() > job.prep_deadline_s)
			{
				job.error = "not_seated";
				return true;
			}

			return false;
		}

		if (vehicleCommand.IsGettingIn())
		{
			if (m_JobRunner.GetElapsedS() > job.prep_deadline_s)
			{
				job.error = "not_seated";
				return true;
			}

			return false;
		}

		if (vehicleCommand.GetVehicleSeat() != DayZPlayerConstants.VEHICLESEAT_DRIVER)
		{
			job.error = "not_driver";
			return true;
		}

		CarScript car = CarScript.Cast(vehicleCommand.GetTransport());
		if (!car)
		{
			job.error = "no_vehicle";
			return true;
		}

		job.subject = car;
		CaptureDriveProbeClientOwnership(job, car);

		if (!job.fixture_attempted)
		{
			RestoreGameplay();
			if (job.args && job.args.mode == "suppress")
			{
				SuppressGameplay();
			}

			if (!IsDriveClientVehicleFixtureReady(car))
			{
				// Client-side OnDebugSpawn may be no-op under server authority; S0 also conditions server-side.
				car.OnDebugSpawn();
			}

			job.fixture_attempted = true;
		}

		if (IsDriveClientVehicleFixtureReady(car))
		{
			job.vehicle_fixture_ready = true;
			job.phase = DRIVE_CLIENT_PHASE_IGNITE;
			return false;
		}

		if (m_JobRunner.GetElapsedS() > job.prep_deadline_s)
		{
			job.vehicle_fixture_ready = false;
			job.phase = DRIVE_CLIENT_PHASE_REPORT;
			return true;
		}

		return false;
	}

	protected void CaptureDriveProbeClientOwnership(MCPJob job, CarScript car)
	{
		if (!job || !car)
		{
			return;
		}

		job.net_strategy = EncodeNetworkMoveStrategy(car.GetNetworkMoveStrategy());
		job.is_owner = car.IsOwner();
		job.is_authority_owner = car.IsAuthorityOwner();

		PlayerIdentity ownerIdentity = car.GetOwnerIdentity();
		if (ownerIdentity)
		{
			job.owner_identity = ownerIdentity.GetPlainId();
		}
		else
		{
			job.owner_identity = "";
		}

		int lowBits = 0;
		int highBits = 0;
		car.GetNetworkID(lowBits, highBits);
		job.net_id_low = lowBits;
		job.net_id_high = highBits;
	}

	protected bool IsDriveClientVehicleFixtureReady(CarScript car)
	{
		if (!car)
		{
			return false;
		}

		if (car.WheelCountPresent() != car.WheelCount())
		{
			return false;
		}

		if (car.GetFluidFraction(CarFluid.FUEL) <= 0.0)
		{
			return false;
		}

		if (car.IsVitalCarBattery() || car.IsVitalTruckBattery())
		{
			if (!car.GetBattery())
			{
				return false;
			}
		}

		if (car.IsVitalSparkPlug())
		{
			string sparkSlot = "SparkPlug";
			if (!car.FindAttachmentBySlotName(sparkSlot))
			{
				return false;
			}
		}

		return true;
	}

	protected int EncodeNetworkMoveStrategy(NetworkMoveStrategy strategy)
	{
		if (strategy == NetworkMoveStrategy.NONE)
		{
			return 0;
		}

		if (strategy == NetworkMoveStrategy.LATEST)
		{
			return 1;
		}

		if (strategy == NetworkMoveStrategy.PHYSICS)
		{
			return 2;
		}

		return -1;
	}

	protected bool ApplyCameraSet(MCPJob job)
	{
		if (!job || !job.args)
		{
			if (job)
			{
				job.error = "bad_args";
			}
			return false;
		}

		MCPCameraValidation validation = ValidateCameraArgs(job.args);
		if (!validation.ok)
		{
			job.error = validation.error;
			return false;
		}

		// A camera_set during a camera_path_play ends the path as aborted (d026).
		StopCameraPath();
		// A release still handing off would share the free camera and the player
		// simulation with this apply: finish it first (f47b). No-op otherwise.
		FinishCameraHandoff();
		SuppressGameplay();
		// 702f: OverrideDOF is global, so every camera_set clears any previous
		// DOF first; a failed apply leaves it off, and camera_set_focus sets
		// the new one after SetActive(true).
		ClearCameraDOF("camera_set");

		if (validation.mode_id == CAMERA_MODE_FREE)
		{
			return ApplyFreeCamera(job, validation);
		}

		DeleteOwnedCamera();

		string cameraType = "staticcamera";
		Object cameraObject = g_Game.CreateObject(cameraType, validation.pos, true);
		Camera cam = Camera.Cast(cameraObject);
		if (!cam)
		{
			job.error = "camera_create_failed";
			return false;
		}

		if (validation.mode_id == CAMERA_MODE_MATRIX)
		{
			vector matrix[4];
			if (!ArrayToMatrix(job.args.cam_matrix, matrix))
			{
				job.error = "bad_args";
				g_Game.ObjectDelete(cam);
				return false;
			}
			cam.SetTransform(matrix);
		}
		else
		{
			cam.SetPosition(validation.pos);
			if (validation.mode_id == CAMERA_MODE_LOOKAT)
			{
				cam.LookAt(validation.look_at);
			}
			else
			{
				cam.SetOrientation(validation.orient);
			}
		}

		if (validation.fov > 0.0)
		{
			cam.SetFOV(validation.fov);
		}

		cam.SetActive(true);
		// camera_set_focus only, after the camera is active, with the five
		// OverrideDOF arguments its dispatch checked (702f).
		if (job.camera_focus)
		{
			ApplyCameraDOF(job.args);
		}
		m_ActiveCam = cam;
		m_ActiveCamOwned = true;
		return true;
	}

	protected bool ApplyFreeCamera(MCPJob job, MCPCameraValidation validation)
	{
		FreeDebugCamera freeCam = FreeDebugCamera.GetInstance();
		if (!freeCam)
		{
			job.error = "camera_create_failed";
			return false;
		}

		// Switching away from an owned staticcamera has to drop it first: the
		// assignments at the end of this method overwrite m_ActiveCam and clear
		// m_ActiveCamOwned, which would strand the old camera in the world with no
		// reference left to delete it. Bare DeleteOwnedCamera, not ReleaseCamera,
		// to match what the static path already does when it replaces a camera.
		DeleteOwnedCamera();

		PlayerBase player = PlayerBase.Cast(GetGame().GetPlayer());
		if (player)
		{
			player.DisableSimulation(true);
			m_PlayerSimulationDisabled = true;
		}

		freeCam.SetPosition(validation.pos);
		if (job.args.look_at && job.args.look_at.Count() == 3)
		{
			freeCam.LookAt(validation.look_at);
		}
		else
		{
			freeCam.SetOrientation(validation.orient);
		}

		if (validation.fov > 0.0)
		{
			freeCam.SetFOV(validation.fov);
		}

		freeCam.SetActive(true);
		// camera_set_focus only, after the free camera is active (702f).
		if (job.camera_focus)
		{
			ApplyCameraDOF(job.args);
		}
		m_ActiveCam = freeCam;
		m_ActiveCamOwned = false;
		return true;
	}

	// 702f: CGame.OverrideDOF parameter order from 3_game/global/game.c:1379.
	protected void ApplyCameraDOF(MCPArgs args)
	{
		if (!args || !GetGame())
		{
			return;
		}

		g_Game.OverrideDOF(true, args.focus_distance, args.focus_length, args.focus_length_near, args.focus_blur, args.focus_depth_offset);
		m_CameraDOFActive = true;
		Log("camera dof on distance=" + args.focus_distance + " length=" + args.focus_length + " length_near=" + args.focus_length_near + " blur=" + args.focus_blur + " depth_offset=" + args.focus_depth_offset);
	}

	// 702f: turns off the DOF this bridge set, with vanilla's off arguments
	// from 3_game/ppemanager/materials/matclasses/exceptions/ppedof.c:70.
	protected void ClearCameraDOF(string reason)
	{
		if (!m_CameraDOFActive)
		{
			return;
		}

		m_CameraDOFActive = false;
		if (!GetGame())
		{
			return;
		}

		g_Game.OverrideDOF(false, 0.0, 0.0, 0.0, 0.0, 1.0);
		Log("camera dof off reason=" + reason);
	}

	override void MCP_PostJobSuccess(MCPJob job)
	{
		if (!job)
		{
			return;
		}

		if (job.kind == "lease_close")
		{
			PostLeaseCloseJob(job, false);
			return;
		}

		if (job.kind == "client_perf")
		{
			PostClientPerfSuccess(job);
			return;
		}

		if (job.kind == "camera_set")
		{
			MCPResult result = new MCPResult();
			result.id = job.id;
			result.ok = true;
			result.tick_poll_sent = job.tick_poll_sent;
			result.tick_poll_callback = job.tick_poll_callback;
			result.tick_dispatch = job.tick_dispatch;
			result.camera = BuildCameraResult(job.args.cam_mode);
			ObserveSeatedCameraApply(result.camera, job.args);
			if (result.camera && result.camera.error == "camera_unmoved_cabin")
			{
				result.ok = false;
				result.error = "camera_unmoved_cabin";
			}
			PostResult(result);
		}

		if (job.kind == "vehicle_get_in")
		{
			PlayerBase getInPlayer;
			HumanCommandVehicle getInCommand;
			Transport getInTransport;
			int getInCrewIndex;
			MCPResult resultGetIn = new MCPResult();
			resultGetIn.id = job.id;
			resultGetIn.ok = true;
			resultGetIn.seated = false;
			resultGetIn.seat = "unknown";
			resultGetIn.type = "";
			resultGetIn.classname = "";
			getInPlayer = PlayerBase.Cast(GetGame().GetPlayer());
			if (getInPlayer)
			{
				getInCommand = getInPlayer.GetCommand_Vehicle();
				if (getInCommand)
				{
					getInTransport = getInCommand.GetTransport();
					if (getInTransport)
					{
						resultGetIn.type = getInTransport.GetType();
						resultGetIn.classname = getInTransport.ClassName();
						resultGetIn.seat = VehicleGetInSeatToken(getInCommand.GetVehicleSeat());
						getInCrewIndex = getInTransport.CrewMemberIndex(getInPlayer);
						if (getInCrewIndex >= 0)
						{
							resultGetIn.seated = true;
						}
					}
				}
			}
			resultGetIn.vehicle_fixture_ready = job.vehicle_fixture_ready;
			resultGetIn.net_strategy = job.net_strategy;
			resultGetIn.is_owner = job.is_owner;
			resultGetIn.is_authority_owner = job.is_authority_owner;
			resultGetIn.owner_identity = job.owner_identity;
			resultGetIn.net_id_low = job.net_id_low;
			resultGetIn.net_id_high = job.net_id_high;
			resultGetIn.tick_poll_sent = job.tick_poll_sent;
			resultGetIn.tick_poll_callback = job.tick_poll_callback;
			resultGetIn.tick_dispatch = job.tick_dispatch;
			PostResult(resultGetIn);
		}

		if (job.kind == "ui_dialog")
		{
			PostUiDialogJob(job);
		}

		if (job.kind == "weapon_action")
		{
			PostWeaponActionJob(job, "");
		}

		// Exactly the reply the restore_gameplay dispatch posts when no handoff runs.
		if (job.kind == "restore_gameplay")
		{
			MCPResult resultRestore = new MCPResult();
			resultRestore.id = job.id;
			resultRestore.ok = true;
			resultRestore.tick_poll_sent = job.tick_poll_sent;
			resultRestore.tick_poll_callback = job.tick_poll_callback;
			resultRestore.tick_dispatch = job.tick_dispatch;
			PostResult(resultRestore);
		}

		// A matched camera_path_release's reply, posted once the camera handoff
		// has finished (the dispatch posts the same reply itself when none ran).
		if (job.kind == "camera_path_release")
		{
			MCPResult resultRelease = new MCPResult();
			resultRelease.id = job.id;
			resultRelease.ok = true;
			resultRelease.matched = true;
			resultRelease.tick_poll_sent = job.tick_poll_sent;
			resultRelease.tick_poll_callback = job.tick_poll_callback;
			resultRelease.tick_dispatch = job.tick_dispatch;
			PostResult(resultRelease);
		}

		if (job.kind == "input_trigger")
		{
			PostInputTriggerJob(job);
		}

		if (job.kind == "input_override")
		{
			PostInputOverrideJob(job);
		}

		if (job.kind == "player_move")
		{
			PostPlayerMoveJob(job);
		}

		if (job.kind == "player_look_at")
		{
			PostPlayerLookAtJob(job);
		}

		if (job.kind == "player_view_set")
		{
			PostPlayerViewSetJob(job);
		}

		if (job.kind == "ui_pause")
		{
			PostUiPauseJob(job);
		}

		if (job.kind == "ui_menu")
		{
			PostUiMenuJob(job);
		}

		if (job.kind == "ui_map")
		{
			PostUiMapJob(job);
		}

		if (job.kind == "dev_free_camera_set")
		{
			PostDevFreeCameraJob(job);
		}

		// ProcessActorEmoteJob is done only when it saw the end.
		if (job.kind == "actor_emote")
		{
			PostActorEmoteJob(job, true);
		}

		if (job.kind == "action_hold")
		{
			PostActionHoldJob(job);
		}
	}

	override void MCP_PostJobFailure(MCPJob job)
	{
		if (job && job.kind == "weapon_action")
		{
			PostWeaponActionJob(job, "");
			return;
		}

		if (job && job.kind == "input_trigger")
		{
			PostInputTriggerJob(job);
			return;
		}

		if (job && job.kind == "input_override")
		{
			PostInputOverrideJob(job);
			return;
		}

		if (job && job.kind == "player_move")
		{
			PostPlayerMoveJob(job);
			return;
		}

		if (job && job.kind == "player_look_at")
		{
			PostPlayerLookAtJob(job);
			return;
		}

		if (job && job.kind == "ui_pause")
		{
			PostUiPauseJob(job);
			return;
		}

		if (job && job.kind == "ui_menu")
		{
			PostUiMenuJob(job);
			return;
		}

		if (job && job.kind == "ui_map")
		{
			PostUiMapJob(job);
			return;
		}

		if (job && job.kind == "dev_free_camera_set")
		{
			PostDevFreeCameraJob(job);
			return;
		}

		if (job && job.kind == "ui_dialog")
		{
			if (m_Dialog && m_Dialog.IsOpen())
			{
				m_Dialog.FinishDisconnected();
			}

			PostUiDialogJob(job);
			return;
		}

		if (!job)
		{
			return;
		}

		MCPResult result = new MCPResult();
		result.id = job.id;
		result.ok = false;
		result.error = job.error;
		result.tick_poll_sent = job.tick_poll_sent;
		result.tick_poll_callback = job.tick_poll_callback;
		result.tick_dispatch = job.tick_dispatch;
		PostResult(result);
	}

	override void MCP_PostJobTimeout(MCPJob job)
	{
		if (!job)
		{
			return;
		}

		if (job.kind == "lease_close")
		{
			PostLeaseCloseJob(job, true);
			return;
		}

		if (job.kind == "ui_dialog")
		{
			if (m_Dialog && m_Dialog.IsOpen())
			{
				m_Dialog.Tick(job.deadline_s);
			}

			PostUiDialogJob(job);
			return;
		}

		if (job.kind == "weapon_action")
		{
			PostWeaponActionJob(job, "weapon_read_timeout");
			return;
		}

		if (job.kind == "input_trigger")
		{
			PostInputTriggerTimeout(job);
			return;
		}

		if (job.kind == "input_override")
		{
			PostInputOverrideTimeout(job);
			return;
		}

		if (job.kind == "player_move")
		{
			PostPlayerMoveTimeout(job);
			return;
		}

		if (job.kind == "player_look_at")
		{
			if (MCPLookAtControl.Generation() == job.generation)
			{
				MCPLookAtControl.ReleaseAtDeadline();
			}
			PostPlayerLookAtJob(job);
			return;
		}

		// wait_s is over: started or timed_out.
		if (job.kind == "actor_emote")
		{
			PostActorEmoteJob(job, false);
			return;
		}

		if (job.kind == "action_hold")
		{
			PostActionHoldJob(job);
			return;
		}

		if (job.kind == "ui_pause")
		{
			PostUiPauseJob(job);
			return;
		}

		if (job.kind == "ui_menu")
		{
			PostUiMenuJob(job);
			return;
		}

		if (job.kind == "ui_map")
		{
			PostUiMapJob(job);
			return;
		}

		if (job.kind == "dev_free_camera_set")
		{
			PostDevFreeCameraJob(job);
			return;
		}

		// A camera_set timeout does not prove the camera was not applied:
		// apply can have succeeded before the settle deadline.
		MCPResult result = new MCPResult();
		result.id = job.id;
		result.ok = false;
		result.error = "timeout";
		// A camera_path_release job is queued only for a matched release, which
		// has already stopped the path, released the camera and restored
		// gameplay; only the handoff wait timed out, so the match still holds.
		if (job.kind == "camera_path_release")
		{
			result.matched = true;
		}
		result.tick_poll_sent = job.tick_poll_sent;
		result.tick_poll_callback = job.tick_poll_callback;
		result.tick_dispatch = job.tick_dispatch;
		PostResult(result);
	}

	protected void PostUiDialogJob(MCPJob job)
	{
		if (!job)
		{
			return;
		}

		MCPResult result = new MCPResult();
		result.id = job.id;
		result.tick_poll_sent = job.tick_poll_sent;
		result.tick_poll_callback = job.tick_poll_callback;
		result.tick_dispatch = job.tick_dispatch;
		if (job.dialog && job.dialog.state != "")
		{
			result.dialog = job.dialog;
			result.ok = true;
			result.error = "";
		}
		else
		{
			result.ok = false;
			if (job.error != "")
			{
				result.error = job.error;
			}
			else
			{
				result.error = "dialog_no_state";
			}
		}

		PostResult(result);
	}

	override void MCP_ClearJobRefs(MCPJob job)
	{
		if (!job)
		{
			return;
		}

		job.actor = null;
		job.subject = null;
		if (m_DialogJob == job)
		{
			m_DialogJob = null;
		}
	}

	protected MCPCameraValidation ValidateCameraArgs(MCPArgs args)
	{
		MCPCameraValidation validation = new MCPCameraValidation();
		validation.ok = false;

		if (!args)
		{
			validation.error = "bad_args";
			return validation;
		}

		string mode = args.cam_mode;
		if (mode == "")
		{
			mode = "orient";
			args.cam_mode = mode;
		}

		if (mode == "orient")
		{
			validation.mode_id = CAMERA_MODE_ORIENT;
			if (!ArrayToVector(args.cam_pos, validation.pos) || !ArrayToVector(args.cam_orientation, validation.orient))
			{
				validation.error = "bad_args";
				return validation;
			}
		}
		else if (mode == "lookat")
		{
			validation.mode_id = CAMERA_MODE_LOOKAT;
			if (!ArrayToVector(args.cam_pos, validation.pos) || !ArrayToVector(args.look_at, validation.look_at))
			{
				validation.error = "bad_args";
				return validation;
			}
		}
		else if (mode == "matrix")
		{
			validation.mode_id = CAMERA_MODE_MATRIX;
			if (!ValidateFloatArray(args.cam_matrix, 12))
			{
				validation.error = "bad_args";
				return validation;
			}
			validation.pos = Vector(args.cam_matrix.Get(9), args.cam_matrix.Get(10), args.cam_matrix.Get(11));
		}
		else if (mode == "free")
		{
			validation.mode_id = CAMERA_MODE_FREE;
			if (!ArrayToVector(args.cam_pos, validation.pos))
			{
				validation.error = "bad_args";
				return validation;
			}

			if (args.look_at && args.look_at.Count() == 3)
			{
				if (!ArrayToVector(args.look_at, validation.look_at))
				{
					validation.error = "bad_args";
					return validation;
				}
			}
			else if (!ArrayToVector(args.cam_orientation, validation.orient))
			{
				validation.error = "bad_args";
				return validation;
			}
		}
		else
		{
			validation.error = "bad_args";
			return validation;
		}

		if (args.fov < 0.0 || !IsFiniteFloat(args.fov))
		{
			validation.error = "bad_args";
			return validation;
		}

		// Absent JSON integers arrive as 0, which keeps the three-tick default.
		if (args.settle_ticks < 0 || args.settle_ticks > CAMERA_SETTLE_TICKS_MAX)
		{
			validation.error = "bad_args";
			return validation;
		}

		validation.fov = args.fov;
		validation.ok = true;
		return validation;
	}

	protected float ResolveSettleSeconds(MCPArgs args)
	{
		int ticks = CAMERA_DEFAULT_SETTLE_TICKS;
		if (args && args.settle_ticks > 0)
		{
			ticks = args.settle_ticks;
		}

		return ticks * CAMERA_SETTLE_STEP_S;
	}

	// GetCurrentCamera crashes inside the native getter before it can return
	// null (SUB_BRZ RPTs 2026-09-08, deployed BuildCameraResult:3664).
	// A local player does not prove that the native scripted camera exists.
	// Inspect only our retained instance; absence is not proof of player view.
	protected string CameraReadError()
	{
		if (!IsClientInGame())
		{
			return "client_not_in_game";
		}

		PlayerBase cameraPlayer = PlayerBase.Cast(GetGame().GetPlayer());
		if (!cameraPlayer)
		{
			return "camera_unavailable_player";
		}

		// Generic scripted-camera reject while seated. Presence is live parent
		// Transport + CrewMemberIndex, never GetCommand_Vehicle. BuildCameraResult
		// takes the seated apply/observe branch before treating this as final.
		if (ResolveLiveSeatedTransport(cameraPlayer))
		{
			return "camera_unavailable_vehicle";
		}
		if (cameraPlayer.GetParent())
		{
			return "camera_unavailable_parented_player";
		}

		if (!m_ActiveCam)
		{
			return "camera_unavailable_no_scripted_camera";
		}
		if (!m_ActiveCam.IsActive())
		{
			return "camera_unavailable_inactive";
		}

		return "";
	}

	protected bool CameraErrorIsMissingScripted(string cameraError)
	{
		if (cameraError == "camera_unavailable_no_scripted_camera")
		{
			return true;
		}

		if (cameraError == "camera_unavailable_inactive")
		{
			return true;
		}

		return false;
	}

	protected bool IsNonZeroFiniteVector(vector value)
	{
		if (!IsFiniteFloat(value[0]) || !IsFiniteFloat(value[1]) || !IsFiniteFloat(value[2]))
		{
			return false;
		}

		if (value[0] == 0.0 && value[1] == 0.0 && value[2] == 0.0)
		{
			return false;
		}

		return true;
	}

	// Positive player-view read. DayZPlayer.GetCurrentCameraTransform is a
	// different native from Camera.GetCurrentCamera (the SUB_BRZ crash). A
	// finite non-zero direction is the liberated discriminator; empty or
	// non-finite vectors stay illegible. Never infer player view from the
	// mere absence of m_ActiveCam (0d65 / decision 6).
	protected bool FillPlayerCameraView(MCPCamera camera, PlayerBase cameraPlayer)
	{
		if (!camera || !cameraPlayer)
		{
			return false;
		}

		vector playerPos;
		vector playerDir;
		vector playerRot;
		cameraPlayer.GetCurrentCameraTransform(playerPos, playerDir, playerRot);
		if (!IsFiniteFloat(playerPos[0]) || !IsFiniteFloat(playerPos[1]) || !IsFiniteFloat(playerPos[2]))
		{
			return false;
		}

		if (!IsNonZeroFiniteVector(playerDir))
		{
			return false;
		}

		VectorToArray(playerPos, camera.pos);
		VectorToArray(playerDir, camera.dir);
		camera.ok = true;
		camera.viewport_moved = false;
		camera.view = "player";
		camera.error = "";
		return true;
	}

	// Observe-only seated view. Parent+crew is already established by
	// CameraReadError → camera_unavailable_vehicle. GetCommand_Vehicle is
	// never presence. A readable transform is view=vehicle, not scripted.
	protected bool FillSeatedCameraView(MCPCamera camera, PlayerBase cameraPlayer)
	{
		if (!camera || !cameraPlayer)
		{
			return false;
		}

		if (!ResolveLiveSeatedTransport(cameraPlayer))
		{
			return false;
		}

		vector playerPos;
		vector playerDir;
		vector playerRot;
		cameraPlayer.GetCurrentCameraTransform(playerPos, playerDir, playerRot);
		if (!IsFiniteFloat(playerPos[0]) || !IsFiniteFloat(playerPos[1]) || !IsFiniteFloat(playerPos[2]))
		{
			return false;
		}

		if (!IsNonZeroFiniteVector(playerDir))
		{
			return false;
		}

		VectorToArray(playerPos, camera.pos);
		VectorToArray(playerDir, camera.dir);
		camera.ok = true;
		camera.viewport_moved = false;
		camera.view = "vehicle";
		camera.error = "";
		return true;
	}

	protected bool RequestedCameraPosition(MCPArgs args, out vector requested)
	{
		MCPCameraValidation validation = ValidateCameraArgs(args);
		if (!validation || !validation.ok)
		{
			return false;
		}

		requested = validation.pos;
		return IsFiniteFloat(requested[0]) && IsFiniteFloat(requested[1]) && IsFiniteFloat(requested[2]);
	}

	protected bool CameraPositionsMatch(vector observed, vector requested)
	{
		float dx = observed[0] - requested[0];
		float dy = observed[1] - requested[1];
		float dz = observed[2] - requested[2];
		float eps = CAMERA_SEATED_POSE_EPS_M;
		return (dx * dx) + (dy * dy) + (dz * dz) <= (eps * eps);
	}

	// Apply vs observe: after seated camera_set with no mounted camera (a
	// mounted one already reads as scripted, 2277), compare the observed
	// GetCurrentCameraTransform to the requested pose. An unmoved cabin stays
	// view=vehicle and fails.
	protected void ObserveSeatedCameraApply(MCPCamera camera, MCPArgs args)
	{
		if (!camera || camera.view != "vehicle")
		{
			return;
		}

		vector requested;
		if (!RequestedCameraPosition(args, requested) || !camera.pos || camera.pos.Count() < 3)
		{
			camera.ok = false;
			camera.viewport_moved = false;
			camera.view = "vehicle";
			camera.error = "camera_unmoved_cabin";
			return;
		}

		vector observed = Vector(camera.pos.Get(0), camera.pos.Get(1), camera.pos.Get(2));
		if (CameraPositionsMatch(observed, requested))
		{
			camera.ok = true;
			camera.view = "scripted";
			camera.viewport_moved = true;
			camera.error = "";
			return;
		}

		camera.ok = false;
		camera.viewport_moved = false;
		camera.view = "vehicle";
		camera.error = "camera_unmoved_cabin";
	}

	protected MCPCamera BuildCameraResult(string mode)
	{
		MCPCamera camera = new MCPCamera();
		camera.applied_mode = mode;

		// Shared by camera_get and the camera_set report (outside Dispatch).
		// Rejected snapshots keep pos/matrix/dir empty (ctor-initialized).
		string cameraError = CameraReadError();
		PlayerBase seatedPlayer = PlayerBase.Cast(GetGame().GetPlayer());
		if (ResolveLiveSeatedTransport(seatedPlayer))
		{
			// fb-20261026-152109-2277: a camera this bridge mounted renders while the
			// player sits, and the cabin transform does not follow it. Read it as
			// off a vehicle, from m_ActiveCam below; the cabin only without one.
			if (m_ActiveCam && m_ActiveCam.IsActive())
			{
				cameraError = "";
			}
			else
			{
				if (FillSeatedCameraView(camera, seatedPlayer))
				{
					return camera;
				}

				camera.ok = false;
				camera.viewport_moved = false;
				camera.view = "";
				camera.error = cameraError;
				return camera;
			}
		}

		if (CameraErrorIsMissingScripted(cameraError))
		{
			PlayerBase liberatedPlayer = PlayerBase.Cast(GetGame().GetPlayer());
			if (FillPlayerCameraView(camera, liberatedPlayer))
			{
				return camera;
			}

			camera.ok = false;
			camera.viewport_moved = false;
			camera.view = "";
			camera.error = "camera_illegible_player_transform";
			return camera;
		}

		if (cameraError != "")
		{
			camera.ok = false;
			camera.viewport_moved = false;
			camera.view = "";
			camera.error = cameraError;
			return camera;
		}

		camera.ok = true;
		camera.view = "scripted";
		Camera current = m_ActiveCam;
		vector matrix[4];
		current.GetTransform(matrix);
		MatrixToArray(matrix, camera.matrix);
		VectorToArray(current.GetWorldPosition(), camera.pos);
		VectorToArray(matrix[2], camera.dir);
		camera.viewport_moved = true;
		return camera;
	}

	protected bool ArrayToVector(array<float> values, out vector result)
	{
		if (!ValidateFloatArray(values, 3))
		{
			return false;
		}

		result = Vector(values.Get(0), values.Get(1), values.Get(2));
		return true;
	}

	protected bool ValidateFloatArray(array<float> values, int expectedCount)
	{
		if (!values || values.Count() != expectedCount)
		{
			return false;
		}

		int i = 0;
		while (i < expectedCount)
		{
			float value = values.Get(i);
			if (!IsFiniteFloat(value))
			{
				return false;
			}
			i = i + 1;
		}

		return true;
	}

	protected void VectorToArray(vector v, array<float> a)
	{
		a.Clear();
		a.Insert(v[0]);
		a.Insert(v[1]);
		a.Insert(v[2]);
	}

	protected void MatrixToArray(vector matrix[4], array<float> a)
	{
		a.Clear();
		int row = 0;
		while (row < 4)
		{
			vector v = matrix[row];
			a.Insert(v[0]);
			a.Insert(v[1]);
			a.Insert(v[2]);
			row = row + 1;
		}
	}

	protected bool ArrayToMatrix(array<float> values, out vector matrix[4])
	{
		if (!ValidateFloatArray(values, 12))
		{
			return false;
		}

		int row = 0;
		while (row < 4)
		{
			int offset = row * 3;
			matrix[row] = Vector(values.Get(offset), values.Get(offset + 1), values.Get(offset + 2));
			row = row + 1;
		}

		return true;
	}

	protected bool IsFiniteFloat(float value)
	{
		if (value != value)
		{
			return false;
		}

		return true;
	}

	protected bool IsValidTraceId(string traceId)
	{
		if (traceId.Length() != 32)
		{
			return false;
		}

		string allowed = "0123456789abcdef";
		int index = 0;
		while (index < traceId.Length())
		{
			if (allowed.IndexOf(traceId.Substring(index, 1)) < 0)
			{
				return false;
			}
			index = index + 1;
		}
		return true;
	}

	protected bool StringHasPrefix(string value, string prefix)
	{
		if (value.Length() < prefix.Length())
		{
			return false;
		}

		if (value.Substring(0, prefix.Length()) == prefix)
		{
			return true;
		}

		return false;
	}

	protected bool DispatchActionCursor(MCPCommand command, MCPResult result)
	{
		Mission mission;
		IngameHud hud;
		ActionTargetsCursor cursor;
		PlayerBase player;
		player = PlayerBase.Cast(GetGame().GetPlayer());
		if (!player || !player.IsPlayerSelected())
		{
			result.ok = false;
			result.error = "no_player";
			return true;
		}
		mission = GetGame().GetMission();
		if (mission)
		{
			hud = IngameHud.Cast(mission.GetHud());
		}
		if (!hud)
		{
			result.ok = false;
			result.error = "cursor_unavailable";
			return true;
		}
		cursor = hud.MCP_ActionTargetsCursor();
		if (!cursor)
		{
			result.ok = false;
			result.error = "cursor_unavailable";
			return true;
		}
		if (cursor.MCP_Readiness() != "")
		{
			result.ok = false;
			result.error = cursor.MCP_Readiness();
			return true;
		}
		result.action_cursor = new MCPActionCursor();
		cursor.MCP_Fill(result.action_cursor, MCPFrame.Tick());
		result.ok = true;
		return true;
	}

	protected bool DispatchPlayerLookAt(MCPCommand command, MCPResult result)
	{
		PlayerBase player;
		vector target;
		float budget;
		string refusal;
		int generation;
		MCPJob job;
		if (!command.args || !ArrayToVector(command.args.pos, target))
		{
			result.ok = false;
			result.error = "bad_pos";
			return true;
		}
		player = PlayerBase.Cast(GetGame().GetPlayer());
		if (!player)
		{
			result.ok = false;
			result.error = "no_player";
			return true;
		}
		if (m_ActiveCam || m_CameraHandoffPending)
		{
			result.ok = false;
			result.error = "script_camera";
			return true;
		}
		if (MCPWeaponControl.IsBusy())
		{
			result.ok = false;
			result.error = "controller_busy";
			return true;
		}
		if (HasExclusiveJob() || MCPLookAtControl.IsActive())
		{
			result.ok = false;
			result.error = "busy";
			return true;
		}
		refusal = MCPLookAtControl.PoseRefusal(player);
		if (refusal != "")
		{
			result.ok = false;
			result.error = refusal;
			return true;
		}
		budget = command.args.timeout_s;
		if (budget <= 0.0)
		{
			result.ok = false;
			result.error = "bad_timeout";
			return true;
		}
		if (budget > 3.0)
		{
			budget = 3.0;
		}
		// input_busy starts no look on either side (MCPLookAtControl.Begin);
		// a previous look's pending release may still have left first.
		refusal = MCPLookAtControl.Begin(player, target, budget, command.id);
		if (refusal != "")
		{
			result.ok = false;
			result.error = refusal;
			return true;
		}
		generation = MCPLookAtControl.Generation();
		job = new MCPJob();
		job.id = command.id;
		job.kind = "player_look_at";
		job.generation = generation;
		job.deadline_s = m_JobRunner.GetElapsedS() + budget;
		job.tick_poll_sent = result.tick_poll_sent;
		job.tick_poll_callback = result.tick_poll_callback;
		job.tick_dispatch = result.tick_dispatch;
		m_JobRunner.AddJob(job);
		return false;
	}

	protected bool DispatchPlayerLookAtRelease(MCPCommand command, MCPResult result)
	{
		if (!command.args || command.args.command_id <= 0)
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}
		MCPLookAtControl.ReleaseOwned(command.args.command_id, "cancelled");
		result.ok = true;
		return true;
	}

	protected bool ProcessPlayerLookAtJob(MCPJob job)
	{
		if (!job)
		{
			return false;
		}
		if (MCPLookAtControl.Generation() != job.generation)
		{
			job.error = "snapshot_invalidated";
			return true;
		}
		if (!MCPLookAtControl.IsFinished())
		{
			return false;
		}
		return true;
	}

	protected void PostPlayerLookAtJob(MCPJob job)
	{
		MCPResult result;
		if (!job)
		{
			return;
		}
		result = new MCPResult();
		result.id = job.id;
		result.tick_poll_sent = job.tick_poll_sent;
		result.tick_poll_callback = job.tick_poll_callback;
		result.tick_dispatch = job.tick_dispatch;
		MCPLookAtReport report;
		MCPLookAt lookAt = new MCPLookAt();
		result.look_at = lookAt;
		report = new MCPLookAtReport();
		MCPLookAtControl.Fill(report);
		lookAt.converged = report.converged;
		lookAt.error_initial_deg = report.error_initial_deg;
		lookAt.error_final_deg = report.error_final_deg;
		lookAt.ticks = report.ticks;
		lookAt.duration_s = report.duration_s;
		lookAt.pose = report.pose;
		lookAt.termination = report.termination;
		lookAt.stable_ticks = report.stable_ticks;
		lookAt.hold_ticks = report.hold_ticks;
		lookAt.pulses = report.pulses;
		result.ok = true;
		if (job.error != "")
		{
			result.ok = false;
			result.error = job.error;
		}
		PostResult(result);
	}

	// player_view_set (854c): first or third person for the local player through
	// DayZPlayerImplement.SetIsInThirdPerson (dayzplayerimplement.c:307-310 in
	// 1.30, :304-307 in 1.29). Vanilla's only call is in
	// PluginDeveloper.SpawnFromClipboard (plugindeveloper.c:793-805 in 1.30,
	// :744-756 in 1.29), which flips the flag back to undo the view key. The flag
	// is not networked, so the server's copy of the player keeps its own. The
	// input system is not touched: the view key still toggles the flag
	// (HandleView). CameraHandler (dayzplayerimplement.c:2845 in 1.30, :2811 in
	// 1.29) reads the flag only when its optics and iron-sights branches have not
	// returned first (1.30: returns at :2860 and :2864, flag read at :2872; 1.29:
	// :2826, :2830, read at :2838), so with optics or sights up the flag does not
	// pick the camera. The reply still waits one fixed settle
	// (ProcessPlayerViewSetJob) and reads once. Dispatch answers
	// client_not_in_game before this when GetPlayer() is null, so no_player here
	// is a local player that is not a PlayerBase.
	protected bool DispatchPlayerViewSet(MCPCommand command, MCPResult result)
	{
		PlayerBase player;
		bool third;
		MCPJob job;
		if (!command.args || (command.args.view != "first" && command.args.view != "third"))
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}
		player = PlayerBase.Cast(GetGame().GetPlayer());
		if (!player)
		{
			result.ok = false;
			result.error = "no_player";
			return true;
		}
		// Under camera_set's camera the player camera is not what renders;
		// refused with the code player_look_at uses for it.
		if (m_ActiveCam || m_CameraHandoffPending)
		{
			result.ok = false;
			result.error = "script_camera";
			return true;
		}
		// Exclusive client jobs only: HasExclusiveJob leaves out ui_dialog,
		// weapon_action, input_trigger and player_move.
		if (HasExclusiveJob())
		{
			result.ok = false;
			result.error = "busy";
			return true;
		}
		third = command.args.view == "third";
		player.SetIsInThirdPerson(third);
		job = new MCPJob();
		job.id = command.id;
		job.kind = "player_view_set";
		job.args = command.args;
		job.sample_start_s = m_JobRunner.GetElapsedS();
		// camera_set's default settle: three steps of CAMERA_SETTLE_STEP_S.
		job.sample_s_target = CAMERA_SETTLE_STEP_S * CAMERA_DEFAULT_SETTLE_TICKS;
		job.deadline_s = job.sample_start_s + job.sample_s_target + CAMERA_JOB_TIMEOUT_S;
		job.tick_poll_sent = result.tick_poll_sent;
		job.tick_poll_callback = result.tick_poll_callback;
		job.tick_dispatch = result.tick_dispatch;
		m_JobRunner.AddJob(job);
		return false;
	}

	// Done once the time the runner accumulates from its timeslices reaches the
	// settle: not a wall-clock bound, and not proof the camera finished moving.
	// The job counts as exclusive (HasExclusiveJob), so camera_set answers busy
	// until the reply is posted.
	protected bool ProcessPlayerViewSetJob(MCPJob job)
	{
		float elapsed;
		if (!job)
		{
			return false;
		}
		elapsed = m_JobRunner.GetElapsedS() - job.sample_start_s;
		return elapsed >= job.sample_s_target;
	}

	// person_view is the flag CameraHandler reads (IsInThirdPerson,
	// dayzplayerimplement.c:302-305 in 1.30, :299-302 in 1.29). camera_class is
	// the class of the camera the engine picked: DayZPlayer.GetCurrentCamera
	// (dayzplayer.c:1234 in 1.30, :1216 in 1.29), not the static
	// Camera.GetCurrentCamera of the SUB_BRZ crash. A view the engine did not
	// keep is view_not_applied with both fields filled, as when the server
	// disables third person: while it is disabled, HandleView resets the flag,
	// past its dead-player guard (1.30: guard :2020, return :2026, reset :2045;
	// 1.29: :2004, :2010, :2028), and in 1.30 CameraHandler does too on foot
	// (:2918-2919). The view was already set when no_player (the player is
	// gone) or script_camera answers here.
	protected void PostPlayerViewSetJob(MCPJob job)
	{
		MCPResult result;
		PlayerBase player;
		DayZPlayerCamera playerCamera;
		if (!job)
		{
			return;
		}
		result = new MCPResult();
		result.id = job.id;
		result.tick_poll_sent = job.tick_poll_sent;
		result.tick_poll_callback = job.tick_poll_callback;
		result.tick_dispatch = job.tick_dispatch;
		player = PlayerBase.Cast(GetGame().GetPlayer());
		if (!player)
		{
			result.ok = false;
			result.error = "no_player";
			PostResult(result);
			return;
		}
		// Second guard: camera_set is refused busy while this job runs.
		if (m_ActiveCam || m_CameraHandoffPending)
		{
			result.ok = false;
			result.error = "script_camera";
			PostResult(result);
			return;
		}
		result.person_view = "first";
		if (player.IsInThirdPerson())
		{
			result.person_view = "third";
		}
		playerCamera = player.GetCurrentCamera();
		if (playerCamera)
		{
			result.camera_class = playerCamera.ClassName();
		}
		result.ok = true;
		if (!job.args || result.person_view != job.args.view)
		{
			result.ok = false;
			result.error = "view_not_applied";
		}
		PostResult(result);
	}

	// actor_emote (inbox 36fa): one emote on the local player through
	// EmoteManager.CreateEmoteCBFromMenu, the call the gestures menu makes
	// (1.29 and 1.30 gesturesmenu.c:655). EmoteManager.Update then sends the
	// request and the server answers it as it answers a person's gesture
	// (1.30 emotemanager.c:480, :538, :551). end asks the server to end the
	// playing emote (EmoteManager.MCP_RequestEmoteEnd, MCP_Emote.c). Refused
	// before anything is sent: a name outside the catalog or a wait_s outside
	// 0.5..30 (bad_args), a local player that is not a PlayerBase (no_player;
	// with no local player Dispatch answers client_not_in_game before this
	// handler) or no emote manager (no_emote_manager); a new emote while
	// IsEmotePlaying() reads true (an emote playing, a request pending or the
	// player surrendered, 1.30 emotemanager.c:1328-1331), or one that
	// CanPlayEmote and CanPlayEmoteClientCheck refuse (two of the checks
	// SendEmoteRequestSync makes, 1.30 emotemanager.c:899), is emote_rejected;
	// end while no emote plays (m_bEmoteIsPlaying false, a pending request
	// included) is no_emote_playing. The job then watches m_bEmoteIsPlaying for
	// wait_s (ProcessActorEmoteJob). An emote that is already playing is
	// refused because the watch could not tell it from the new one; a pending
	// request or a surrender the player made stays a refusal too (a request the
	// server refused while surrendered would end in ClearSurrenderState,
	// 1.30 emotemanager.c:314-315). So is any actor_emote, end included, while
	// another one's job still watches: that emote may not play yet, and two
	// jobs would watch the same flag.
	protected bool DispatchActorEmote(MCPCommand command, MCPResult result)
	{
		PlayerBase player;
		EmoteManager emotes;
		int emoteId;
		bool isEnd;
		float waitS;
		MCPJob job;
		if (!command.args)
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}
		isEnd = command.args.emote == "end";
		emoteId = ActorEmoteId(command.args.emote);
		if (!isEnd && emoteId <= 0)
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}
		waitS = command.args.wait_s;
		if (!IsStrictFinite(waitS) || waitS < ACTOR_EMOTE_WAIT_MIN_S || waitS > ACTOR_EMOTE_WAIT_MAX_S)
		{
			result.ok = false;
			result.error = "bad_args";
			return true;
		}
		if (m_JobRunner.CountOfKind("actor_emote") > 0)
		{
			result.ok = false;
			result.error = "emote_rejected";
			result.emote_state = "rejected";
			return true;
		}
		player = PlayerBase.Cast(GetGame().GetPlayer());
		if (!player)
		{
			result.ok = false;
			result.error = "no_player";
			return true;
		}
		emotes = player.GetEmoteManager();
		if (!emotes)
		{
			result.ok = false;
			result.error = "no_emote_manager";
			return true;
		}
		if (isEnd)
		{
			if (!emotes.m_bEmoteIsPlaying)
			{
				result.ok = false;
				result.error = "no_emote_playing";
				result.emote_state = "rejected";
				return true;
			}
			if (!emotes.MCP_RequestEmoteEnd())
			{
				result.ok = false;
				result.error = "emote_rejected";
				result.emote_state = "rejected";
				return true;
			}
		}
		else
		{
			// 36fa: each check refuses on its own, naming itself in reason,
			// with the player's stance: rps_r, rps_p and rps_s are standing
			// only in 1.30 (emoteclasses.c:528, emotemanager.c:262), and
			// dabbing is not registered there (emoteconstructor.c:53).
			if (emotes.IsEmotePlaying())
			{
				result.ok = false;
				result.error = "emote_rejected";
				result.emote_state = "rejected";
				result.reason = "is_emote_playing";
				result.stance = ActorEmoteStance(player);
				return true;
			}
			if (!emotes.CanPlayEmote(emoteId))
			{
				result.ok = false;
				result.error = "emote_rejected";
				result.emote_state = "rejected";
				result.reason = "can_play_emote";
				result.stance = ActorEmoteStance(player);
				return true;
			}
			if (!emotes.CanPlayEmoteClientCheck(emoteId))
			{
				result.ok = false;
				result.error = "emote_rejected";
				result.emote_state = "rejected";
				result.reason = "can_play_emote_client_check";
				result.stance = ActorEmoteStance(player);
				return true;
			}
			emotes.CreateEmoteCBFromMenu(emoteId);
			m_MCPEmoteStarted = true;
		}
		job = new MCPJob();
		job.id = command.id;
		job.kind = "actor_emote";
		job.emote_end = isEnd;
		job.emote_request_s = GetGame().GetTickTime();
		job.wait_s = waitS;
		job.deadline_s = m_JobRunner.GetElapsedS() + waitS;
		job.tick_poll_sent = result.tick_poll_sent;
		job.tick_poll_callback = result.tick_poll_callback;
		job.tick_dispatch = result.tick_dispatch;
		m_JobRunner.AddJob(job);
		return false;
	}

	// The local player's stance for an actor_emote refusal (36fa): the
	// DayZPlayerConstants name of HumanMovementState.m_iStanceIdx
	// (human.c:1153-1157), "" for another index.
	protected string ActorEmoteStance(PlayerBase player)
	{
		HumanMovementState state;
		state = new HumanMovementState();
		player.GetMovementState(state);
		if (state.m_iStanceIdx == DayZPlayerConstants.STANCEIDX_ERECT)
		{
			return "erect";
		}
		if (state.m_iStanceIdx == DayZPlayerConstants.STANCEIDX_CROUCH)
		{
			return "crouch";
		}
		if (state.m_iStanceIdx == DayZPlayerConstants.STANCEIDX_PRONE)
		{
			return "prone";
		}
		if (state.m_iStanceIdx == DayZPlayerConstants.STANCEIDX_RAISEDERECT)
		{
			return "raised_erect";
		}
		if (state.m_iStanceIdx == DayZPlayerConstants.STANCEIDX_RAISEDCROUCH)
		{
			return "raised_crouch";
		}
		if (state.m_iStanceIdx == DayZPlayerConstants.STANCEIDX_RAISEDPRONE)
		{
			return "raised_prone";
		}
		return "";
	}

	// actor_emote's closed catalog: each name is the EmoteConstants id of the
	// same name, lowercase (1.30 constants.c:366-409), one that exists in 1.29
	// and 1.30. Not the suicide emote (it kills the player) nor the debug id,
	// nor vomit or surrender. vomit's EmoteStartOverride queues the vomit
	// symptom, which has gameplay effects, in both versions
	// (1.30 emoteclasses.c:753-768; 1.29 :760-775). surrender's differs by
	// version: in 1.30 it only changes the surrender state and returns true
	// (1.30 :449-453), so PlayEmote creates no callback
	// (1.30 emotemanager.c:667-671); in 1.29 it plays its own surrender in and
	// out callbacks (PlaySurrenderInOut, 1.29 emotemanager.c:1156, :1183,
	// :1194) and changes the surrender state and the hands (1.29
	// emoteclasses.c:449-460). In both the surrender state is one that
	// IsEmotePlaying() reads, so every later emote, surrender included, would
	// be emote_rejected: a surrender verb needs its own way out. The same names
	// are ACTOR_EMOTES in loopback.py, plus end, which is not an id. 0 for any
	// other name.
	protected int ActorEmoteId(string emote)
	{
		if (emote == "greeting")
		{
			return EmoteConstants.ID_EMOTE_GREETING;
		}
		if (emote == "sos")
		{
			return EmoteConstants.ID_EMOTE_SOS;
		}
		if (emote == "heart")
		{
			return EmoteConstants.ID_EMOTE_HEART;
		}
		if (emote == "taunt")
		{
			return EmoteConstants.ID_EMOTE_TAUNT;
		}
		if (emote == "lyingdown")
		{
			return EmoteConstants.ID_EMOTE_LYINGDOWN;
		}
		if (emote == "tauntkiss")
		{
			return EmoteConstants.ID_EMOTE_TAUNTKISS;
		}
		if (emote == "facepalm")
		{
			return EmoteConstants.ID_EMOTE_FACEPALM;
		}
		if (emote == "tauntelbow")
		{
			return EmoteConstants.ID_EMOTE_TAUNTELBOW;
		}
		if (emote == "thumb")
		{
			return EmoteConstants.ID_EMOTE_THUMB;
		}
		if (emote == "throat")
		{
			return EmoteConstants.ID_EMOTE_THROAT;
		}
		if (emote == "dance")
		{
			return EmoteConstants.ID_EMOTE_DANCE;
		}
		if (emote == "campfire")
		{
			return EmoteConstants.ID_EMOTE_CAMPFIRE;
		}
		if (emote == "sita")
		{
			return EmoteConstants.ID_EMOTE_SITA;
		}
		if (emote == "sitb")
		{
			return EmoteConstants.ID_EMOTE_SITB;
		}
		if (emote == "thumbdown")
		{
			return EmoteConstants.ID_EMOTE_THUMBDOWN;
		}
		if (emote == "dabbing")
		{
			return EmoteConstants.ID_EMOTE_DABBING;
		}
		if (emote == "timeout")
		{
			return EmoteConstants.ID_EMOTE_TIMEOUT;
		}
		if (emote == "clap")
		{
			return EmoteConstants.ID_EMOTE_CLAP;
		}
		if (emote == "point")
		{
			return EmoteConstants.ID_EMOTE_POINT;
		}
		if (emote == "silent")
		{
			return EmoteConstants.ID_EMOTE_SILENT;
		}
		if (emote == "salute")
		{
			return EmoteConstants.ID_EMOTE_SALUTE;
		}
		if (emote == "rps")
		{
			return EmoteConstants.ID_EMOTE_RPS;
		}
		if (emote == "watching")
		{
			return EmoteConstants.ID_EMOTE_WATCHING;
		}
		if (emote == "hold")
		{
			return EmoteConstants.ID_EMOTE_HOLD;
		}
		if (emote == "listening")
		{
			return EmoteConstants.ID_EMOTE_LISTENING;
		}
		if (emote == "pointself")
		{
			return EmoteConstants.ID_EMOTE_POINTSELF;
		}
		if (emote == "lookatme")
		{
			return EmoteConstants.ID_EMOTE_LOOKATME;
		}
		if (emote == "tauntthink")
		{
			return EmoteConstants.ID_EMOTE_TAUNTTHINK;
		}
		if (emote == "move")
		{
			return EmoteConstants.ID_EMOTE_MOVE;
		}
		if (emote == "down")
		{
			return EmoteConstants.ID_EMOTE_DOWN;
		}
		if (emote == "come")
		{
			return EmoteConstants.ID_EMOTE_COME;
		}
		if (emote == "rps_r")
		{
			return EmoteConstants.ID_EMOTE_RPS_R;
		}
		if (emote == "rps_p")
		{
			return EmoteConstants.ID_EMOTE_RPS_P;
		}
		if (emote == "rps_s")
		{
			return EmoteConstants.ID_EMOTE_RPS_S;
		}
		if (emote == "nod")
		{
			return EmoteConstants.ID_EMOTE_NOD;
		}
		if (emote == "shake")
		{
			return EmoteConstants.ID_EMOTE_SHAKE;
		}
		if (emote == "shrug")
		{
			return EmoteConstants.ID_EMOTE_SHRUG;
		}
		return 0;
	}

	// actor_emote: the first tick m_bEmoteIsPlaying (1.30 emotemanager.c:127)
	// reads true is the start, and a started emote that reads false again is
	// finished. Its only writes are true once CreateEmoteCallback has the
	// callback (1.30 :709-711) and false in OnEmoteEnd (1.30 :501-502), on this
	// client too. A request still pending is not a start: IsEmotePlaying() also
	// counts it (and the surrender state, 1.30 :1330), and a request the server
	// refuses comes back as an INSTACANCEL (1.30 :537-552) that clears the
	// pending flag with no callback (1.30 :304-312), which would read as
	// started then finished. So the watch reads m_bEmoteIsPlaying alone, and
	// such a request answers emote_timed_out. end starts nothing: it is
	// finished once m_bEmoteIsPlaying reads false. No local player or emote
	// manager reads as not playing.
	// Times are GetTickTime seconds. A tick more than wait_s after the request
	// records nothing and the watch goes on, so the job's deadline, wait_s
	// after the request (MCP_PostJobTimeout, at the first runner tick past
	// it), answers what was reached within wait_s; a tick at exactly wait_s
	// still counts.
	protected bool ProcessActorEmoteJob(MCPJob job)
	{
		PlayerBase player;
		EmoteManager emotes;
		bool playing;
		float nowS;
		nowS = GetGame().GetTickTime();
		if (nowS - job.emote_request_s > job.wait_s)
		{
			return false;
		}
		playing = false;
		player = PlayerBase.Cast(GetGame().GetPlayer());
		if (player)
		{
			emotes = player.GetEmoteManager();
		}
		if (emotes)
		{
			playing = emotes.m_bEmoteIsPlaying;
		}
		if (job.emote_end)
		{
			if (playing)
			{
				return false;
			}
			job.emote_finished_s = nowS;
			m_MCPEmoteStarted = false;
			return true;
		}
		if (playing)
		{
			if (!job.emote_started)
			{
				job.emote_started = true;
				job.emote_started_s = nowS;
			}
			return false;
		}
		if (!job.emote_started)
		{
			return false;
		}
		job.emote_finished_s = nowS;
		m_MCPEmoteStarted = false;
		return true;
	}

	// actor_emote's answer. finished: the job saw the emote start and stop
	// (for end, the playing emote stop) within wait_s. At the first tick past
	// wait_s: started when it started within wait_s and did not stop within
	// it, else emote_timed_out with emote_state timed_out. A new emote's
	// request was sent, so it may still start later; for end the emote still
	// plays, and the end may never have been sent (SendEmoteRequestSync's own
	// checks, MCP_Emote.c).
	// started_after_s and finished_after_s are GetTickTime seconds from the
	// request; a time not reached stays 0 and the tool drops it.
	protected void PostActorEmoteJob(MCPJob job, bool finished)
	{
		MCPResult result;
		if (!job)
		{
			return;
		}
		result = new MCPResult();
		result.id = job.id;
		result.tick_poll_sent = job.tick_poll_sent;
		result.tick_poll_callback = job.tick_poll_callback;
		result.tick_dispatch = job.tick_dispatch;
		if (job.emote_started)
		{
			result.started_after_s = job.emote_started_s - job.emote_request_s;
		}
		if (finished)
		{
			result.ok = true;
			result.emote_state = "finished";
			result.finished_after_s = job.emote_finished_s - job.emote_request_s;
		}
		else if (job.emote_started)
		{
			result.ok = true;
			result.emote_state = "started";
		}
		else
		{
			result.ok = false;
			result.error = "emote_timed_out";
			result.emote_state = "timed_out";
		}
		PostResult(result);
	}

	// ui_pause (fb-20261110-170149-726c): open the client pause menu like Esc
	// (UAUIMenu -> Pause(), 1.30.164289 missiongameplay.c:700-704).
	// Vanilla 1.30.164289 reading:
	// - Synchronous when MENU_INGAME is already open on top or as a parent of a
	//   submenu: Pause() returns in the same call (missiongameplay.c:1294-1297,
	//   :1301-1304; uimanager.c:154-175). Top MENU_INGAME stays MENU_INGAME
	//   (ok=true); a child submenu stays on top (menu_id_after != MENU_INGAME,
	//   pause_not_opened).
	// - Synchronous when the client is in DayZGameState.IN_GAME and the local
	//   player is loaded and not respawning: Pause() calls CloseAllMenus()
	//   (:1319; uimanager.c:78-95) and EnterScriptedMenu(MENU_INGAME,
	//   g_Game.GetUIManager().GetMenu()) (:1322; uimanager.c:4), whose
	//   InGameMenu.Init() re-entrantly hits the MENU_INGAME guard
	//   (ingamemenu.c:73-75; missiongameplay.c:1301-1304) and clears
	//   m_PauseQueued (:1331), leaving MENU_INGAME on top before Pause() returns.
	// - Deferred while connecting/loading or respawning (when !IsPaused()):
	//   Pause() sets m_PauseQueued = true (:1306) and returns before opening the
	//   menu when g_Game.IsClient() && g_Game.GetGameState() !=
	//   DayZGameState.IN_GAME (:1308-1311) or when (player &&
	//   !player.IsPlayerLoaded()) || IsPlayerRespawning() (:1313-1317);
	//   MissionGameplay.OnUpdate drains m_PauseQueued via Pause() on a later
	//   update (:308-311, ahead of bridge.OnTick in modded MissionGameplay.c:25-30).
	// Synchronous branches read menu_id_after immediately and return postNow=true;
	// only when Pause() returned under one of its deferral guards does
	// DispatchUiPause queue an MCPJob on m_JobRunner for ProcessUiPauseJob /
	// PostUiPauseJob to read menu_id_after on the next tick (after
	// MissionGameplay.OnUpdate runs :308-311 ahead of bridge.OnTick), answering
	// ok=true if that next update opened MENU_INGAME or pause_not_opened if
	// loading/respawning kept m_PauseQueued deferred.
	// Queue cleanup and start-pause window (fb-20261112-003154-59da):
	// m_MCPPauseQueued records whether this call newly set m_PauseQueued (leaving
	// a start-up queue from missiongameplay.c:294-299 untouched); any non-ok
	// completion (sync or PostUiPauseJob) cancels an MCP-queued pause still on
	// MissionGameplay and logs "ui_pause queue cancelled id=<id>", while any ok
	// completion only sets m_StartPauseDone so ContinueStartPauseMenu in OnTick
	// (:730 vs :750) never closes the menu ui_pause opened: the ok branches
	// leave m_MCPPauseQueued to MaintainMCPPause, which hands it to
	// m_MCPPauseMenu once vanilla drains the queue (overlapping calls share
	// the mark, so clearing it here could drop another call's queue).
	protected bool DispatchUiPause(MCPCommand command, MCPResult result)
	{
		MissionGameplay mission;
		PlayerBase player;
		UIManager ui;
		UIScriptedMenu menuBefore;
		UIScriptedMenu menuAfter;
		MCPUiPause reply;
		MCPJob job;
		int beforeId;
		int afterId;
		bool queuedBefore;
		bool deferred;
		bool pausedBefore;
		if (!GetGame() || !GetGame().GetPlayer() || GetGame().IsDedicatedServer())
		{
			result.ok = false;
			result.error = "client_not_in_game";
			Log("ui_pause before=-1 after=-1 ok=0 error=client_not_in_game");
			return true;
		}
		mission = MissionGameplay.Cast(GetGame().GetMission());
		if (!mission)
		{
			result.ok = false;
			result.error = "no_mission";
			Log("ui_pause before=-1 after=-1 ok=0 error=no_mission");
			return true;
		}
		beforeId = -1;
		ui = GetGame().GetUIManager();
		if (ui)
		{
			menuBefore = ui.GetMenu();
			if (menuBefore)
			{
				beforeId = menuBefore.GetID();
			}
		}
		queuedBefore = mission.MCP_IsPauseQueued();
		pausedBefore = mission.IsPaused();
		mission.Pause();
		afterId = -1;
		ui = GetGame().GetUIManager();
		if (ui)
		{
			menuAfter = ui.GetMenu();
			if (menuAfter)
			{
				afterId = menuAfter.GetID();
			}
		}
		// §2.6 C14: mark only what this call left for the lease close. A
		// pause already queued, or a menu already open, is someone else's.
		if (!queuedBefore && mission.MCP_IsPauseQueued())
		{
			m_MCPPauseQueued = true;
		}
		if (!pausedBefore && afterId == MENU_INGAME)
		{
			m_MCPPauseMenu = menuAfter;
		}
		reply = new MCPUiPause();
		reply.menu_id_before = beforeId;
		reply.menu_id_after = afterId;
		deferred = false;
		if (!mission.IsPaused() && afterId != MENU_INGAME)
		{
			if (g_Game && g_Game.IsClient() && g_Game.GetGameState() != DayZGameState.IN_GAME)
			{
				deferred = true;
			}
			player = PlayerBase.Cast(GetGame().GetPlayer());
			if ((player && !player.IsPlayerLoaded()) || mission.IsPlayerRespawning())
			{
				deferred = true;
			}
		}
		if (deferred)
		{
			job = new MCPJob();
			job.id = command.id;
			job.kind = "ui_pause";
			job.ui_pause = reply;
			job.sample_start_s = m_JobRunner.GetElapsedS();
			job.deadline_s = job.sample_start_s + CAMERA_JOB_TIMEOUT_S;
			job.tick_poll_sent = result.tick_poll_sent;
			job.tick_poll_callback = result.tick_poll_callback;
			job.tick_dispatch = result.tick_dispatch;
			m_JobRunner.AddJob(job);
			return false;
		}
		result.ui_pause = reply;
		if (afterId == MENU_INGAME)
		{
			result.ok = true;
			m_StartPauseDone = true;
			Log("ui_pause before=" + beforeId + " after=" + afterId + " ok=1");
		}
		else
		{
			result.ok = false;
			result.error = "pause_not_opened";
			Log("ui_pause before=" + beforeId + " after=" + afterId + " ok=0 error=pause_not_opened");
			if (m_MCPPauseQueued && mission.MCP_IsPauseQueued())
			{
				mission.MCP_CancelQueuedPause();
				Log("ui_pause queue cancelled id=" + command.id);
			}
			m_MCPPauseQueued = false;
		}
		return true;
	}

	protected bool ProcessUiPauseJob(MCPJob job)
	{
		if (!job)
		{
			return false;
		}
		return m_JobRunner.GetElapsedS() > job.sample_start_s;
	}

	protected void PostUiPauseJob(MCPJob job)
	{
		MCPResult result;
		MCPUiPause reply;
		MissionGameplay mission;
		UIManager ui;
		UIScriptedMenu menuAfter;
		int beforeId;
		int afterId;
		if (!job)
		{
			return;
		}
		beforeId = -1;
		reply = job.ui_pause;
		if (!reply)
		{
			reply = new MCPUiPause();
		}
		else
		{
			beforeId = reply.menu_id_before;
		}
		afterId = -1;
		if (GetGame())
		{
			mission = MissionGameplay.Cast(GetGame().GetMission());
			ui = GetGame().GetUIManager();
			if (ui)
			{
				menuAfter = ui.GetMenu();
				if (menuAfter)
				{
					afterId = menuAfter.GetID();
				}
			}
		}
		reply.menu_id_before = beforeId;
		reply.menu_id_after = afterId;
		result = new MCPResult();
		result.id = job.id;
		result.tick_poll_sent = job.tick_poll_sent;
		result.tick_poll_callback = job.tick_poll_callback;
		result.tick_dispatch = job.tick_dispatch;
		result.ui_pause = reply;
		if (job.error != "")
		{
			result.ok = false;
			result.error = job.error;
			Log("ui_pause before=" + beforeId + " after=" + afterId + " ok=0 error=" + job.error);
			if (m_MCPPauseQueued && mission && mission.MCP_IsPauseQueued())
			{
				mission.MCP_CancelQueuedPause();
				Log("ui_pause queue cancelled id=" + job.id);
			}
			m_MCPPauseQueued = false;
		}
		else if (afterId == MENU_INGAME)
		{
			result.ok = true;
			m_StartPauseDone = true;
			Log("ui_pause before=" + beforeId + " after=" + afterId + " ok=1");
		}
		else
		{
			result.ok = false;
			result.error = "pause_not_opened";
			Log("ui_pause before=" + beforeId + " after=" + afterId + " ok=0 error=pause_not_opened");
			if (m_MCPPauseQueued && mission && mission.MCP_IsPauseQueued())
			{
				mission.MCP_CancelQueuedPause();
				Log("ui_pause queue cancelled id=" + job.id);
			}
			m_MCPPauseQueued = false;
		}
		PostResult(result);
	}

	// ui_menu_set / ui_map_set (fb-20261112-153815-d4b4): the closed menu
	// table, one site per side (UI_MENU_NAMES in loopback.py is the Python
	// one). "map" is the only entry; another menu arrives with its own
	// ticket and its own vanilla reading.
	protected bool UiMenuId(string menu, out int menuId)
	{
		menuId = -1;
		if (menu == "map")
		{
			menuId = MENU_MAP;
			return true;
		}
		return false;
	}

	// E1: the map menu instance this tool opened, or null. Not ref: the
	// UI manager owns the menu. The mark is the instance, so a map the
	// player or a mod opened, even one opened right after this tool's
	// closed, is never this tool's to clean up after. MaintainMCPMapMenu
	// keeps the mark as long as the menu it names; the lease close
	// closes that menu (StopLeaseCloseMap) and its census counts it.
	protected UIScriptedMenu m_MCPMapMenu;

	// The read of ui_menu_set: open_after is IsMenuOpen (uimanager.c:154),
	// class_name the ClassName() of FindMenu (uimanager.c:160) when open
	// and "" otherwise, menu_id_after the top menu from GetMenu
	// (uimanager.c:59) or -1.
	protected void FillUiMenuRead(MCPUiMenu reply, int menuId)
	{
		UIManager ui;
		UIScriptedMenu top;
		UIScriptedMenu found;
		reply.open_after = false;
		reply.class_name = "";
		reply.menu_id_after = -1;
		if (!GetGame())
		{
			return;
		}
		ui = GetGame().GetUIManager();
		if (!ui)
		{
			return;
		}
		reply.open_after = ui.IsMenuOpen(menuId);
		top = ui.GetMenu();
		if (top)
		{
			reply.menu_id_after = top.GetID();
		}
		if (reply.open_after)
		{
			found = ui.FindMenu(menuId);
			if (found)
			{
				reply.class_name = found.ClassName();
			}
		}
	}

	// ui_menu_set (d4b4): open or close the 2D map without a key press.
	// Vanilla 1.30 reading: MissionGameplay.OnUpdate opens the 2D map on
	// UAMapToggle only behind GetMapIgnoreMapOwnership() &&
	// !GetUse3DMap() (missiongameplay.c:606-615) and then
	// HandleMapToggleByKeyboardShortcut (missiongameplay.c:1459-1473)
	// calls EnterScriptedMenu(MENU_MAP, null) (uimanager.c:4) and adds the
	// "map" input excludes and the MAP input restriction. This tool drops
	// both gates (map ownership and the 3D map) and does the rest, no
	// more: it never calls CloseAll, because another open menu is
	// ui_menu_busy, and it closes through MapMenu.CloseMapMenu
	// (mapmenu.c:332-367), the call vanilla makes when the player closes
	// the map (mapmenu.c:192, :303), on the FindMenu(MENU_MAP) instance
	// so the override of a class a mod creates for MENU_MAP runs.
	// Only MENU_MAP is covered; a mod map opened with another menu id
	// is not seen by this tool. CloseMapMenu only undoes the
	// input excludes and restriction the open added behind its gates
	// (mapmenu.c:352-364), and a subclass override may undo neither.
	// So when the map this tool opened (m_MCPMapMenu) closes here, the
	// tool asks what is still active with IsInputExcludeActive
	// (missiongameplay.c:1135) and IsInputRestrictionActive
	// (missiongameplay.c:1141) and removes each that is, with the same
	// Remove calls and arguments as mapmenu.c:352-364, and nothing
	// else; a map it did not open is only CloseMapMenu. MapMenu is created for
	// MENU_MAP by MissionBase.CreateScriptedMenu (missionbase.c:260-262).
	// Neither path touches the camera, the HUD or the player simulation,
	// and restore_gameplay does not close this menu.
	protected bool DispatchUiMenuSet(MCPCommand command, MCPResult result)
	{
		MissionGameplay mission;
		UIManager ui;
		UIScriptedMenu topBefore;
		MapMenu mapMenu;
		MCPUiMenu reply;
		MCPJob job;
		int menuId;
		int beforeId;
		bool openBefore;
		bool wantOpen;
		bool openedByTool;
		string removed;
		menuId = -1;
		openedByTool = false;
		removed = "none";
		if (!command.args || !UiMenuId(command.args.menu, menuId))
		{
			result.ok = false;
			result.error = "bad_args";
			Log("ui_menu_set ok=0 error=bad_args");
			return true;
		}
		wantOpen = command.args.open;
		if (!GetGame() || !GetGame().GetPlayer() || GetGame().IsDedicatedServer())
		{
			result.ok = false;
			result.error = "client_not_in_game";
			Log("ui_menu_set ok=0 error=client_not_in_game");
			return true;
		}
		mission = MissionGameplay.Cast(GetGame().GetMission());
		if (!mission)
		{
			result.ok = false;
			result.error = "no_mission";
			Log("ui_menu_set ok=0 error=no_mission");
			return true;
		}
		reply = new MCPUiMenu();
		reply.menu = command.args.menu;
		openBefore = false;
		beforeId = -1;
		ui = GetGame().GetUIManager();
		if (ui)
		{
			openBefore = ui.IsMenuOpen(menuId);
			topBefore = ui.GetMenu();
			if (topBefore)
			{
				beforeId = topBefore.GetID();
			}
		}
		reply.open_before = openBefore;
		reply.menu_id_before = beforeId;
		if (openBefore == wantOpen)
		{
			FillUiMenuRead(reply, menuId);
			result.ui_menu = reply;
			result.ok = true;
			if (!wantOpen)
			{
				Log("ui_menu_set menu=" + reply.menu + " before=" + beforeId + " after=" + reply.menu_id_after + " ok=1 removed=none");
			}
			else
			{
				Log("ui_menu_set menu=" + reply.menu + " before=" + beforeId + " after=" + reply.menu_id_after + " ok=1");
			}
			return true;
		}
		if (wantOpen && topBefore)
		{
			FillUiMenuRead(reply, menuId);
			result.ui_menu = reply;
			result.ok = false;
			result.error = "ui_menu_busy";
			Log("ui_menu_set menu=" + reply.menu + " before=" + beforeId + " after=" + reply.menu_id_after + " ok=0 error=ui_menu_busy");
			return true;
		}
		if (ui)
		{
			if (wantOpen)
			{
				ui.EnterScriptedMenu(menuId, null);
				mission.AddActiveInputExcludes({"map"});
				mission.AddActiveInputRestriction(EInputRestrictors.MAP);
				m_MCPMapMenu = ui.FindMenu(menuId);
			}
			else
			{
				mapMenu = MapMenu.Cast(ui.FindMenu(menuId));
				if (mapMenu)
				{
					openedByTool = m_MCPMapMenu && mapMenu == m_MCPMapMenu;
					mapMenu.CloseMapMenu();
					if (openedByTool)
					{
						// mapmenu.c:352-364 may have removed neither of
						// this open's states (a subclass CloseMapMenu
						// that only calls Close() removes none at all).
						// Query each one still active after the override
						// (missiongameplay.c:1135, missiongameplay.c:1141)
						// and remove only that one, with the same Remove
						// calls and arguments as that block.
						if (mission.IsInputExcludeActive("map"))
						{
							mission.RemoveActiveInputExcludes({"map"});
							removed = "map_exclude";
						}
						if (mission.IsInputRestrictionActive(EInputRestrictors.MAP))
						{
							mission.RemoveActiveInputRestriction(EInputRestrictors.MAP);
							if (removed == "map_exclude")
							{
								removed = "map_exclude+map_restriction";
							}
							else
							{
								removed = "map_restriction";
							}
						}
						// CloseMapMenu (mapmenu.c:332-367) calls Close()
						// (uiscriptedmenu.c:31), which may only take
						// effect on a later tick, and a subclass override
						// may keep the menu open at all. The mark falls
						// only once FindMenu (uimanager.c:160) no longer
						// returns this instance; while it does, the map
						// is still this tool's, MaintainMCPMapMenu drops
						// the mark when it goes, and the lease-close
						// census still counts it.
						if (ui.FindMenu(menuId) != m_MCPMapMenu)
						{
							m_MCPMapMenu = null;
						}
					}
				}
			}
		}
		FillUiMenuRead(reply, menuId);
		if (reply.open_after == wantOpen)
		{
			result.ui_menu = reply;
			result.ok = true;
			if (!wantOpen)
			{
				Log("ui_menu_set menu=" + reply.menu + " before=" + beforeId + " after=" + reply.menu_id_after + " ok=1 removed=" + removed);
			}
			else
			{
				Log("ui_menu_set menu=" + reply.menu + " before=" + beforeId + " after=" + reply.menu_id_after + " ok=1");
			}
			return true;
		}
		job = new MCPJob();
		job.id = command.id;
		job.kind = "ui_menu";
		job.ui_menu = reply;
		job.ui_menu_open = wantOpen;
		job.ui_menu_removed = removed;
		job.sample_start_s = m_JobRunner.GetElapsedS();
		job.deadline_s = job.sample_start_s + CAMERA_JOB_TIMEOUT_S;
		job.tick_poll_sent = result.tick_poll_sent;
		job.tick_poll_callback = result.tick_poll_callback;
		job.tick_dispatch = result.tick_dispatch;
		m_JobRunner.AddJob(job);
		return false;
	}

	// An open is done on the first tick after the dispatch, as before.
	// A close is done only when the read sees the map closed: Close()
	// is the "safe way to close window" (uiscriptedmenu.c:30-31) and
	// may only take effect on a later frame, and IsMenuOpen is
	// FindMenu(id) != null (uimanager.c:153-157). In game (run
	// e781fd7b) 4 of 4 closes still read open right after CloseMapMenu
	// and were gone by the next command, so a close re-reads every
	// tick until the map is gone or the job's 5 s deadline posts it.
	protected bool ProcessUiMenuJob(MCPJob job)
	{
		int menuId;
		if (!job)
		{
			return false;
		}
		if (m_JobRunner.GetElapsedS() <= job.sample_start_s)
		{
			return false;
		}
		if (job.ui_menu_open)
		{
			return true;
		}
		if (!job.ui_menu)
		{
			return false;
		}
		menuId = -1;
		if (!UiMenuId(job.ui_menu.menu, menuId))
		{
			return false;
		}
		FillUiMenuRead(job.ui_menu, menuId);
		return !job.ui_menu.open_after;
	}

	protected void PostUiMenuJob(MCPJob job)
	{
		MCPResult result;
		MCPUiMenu reply;
		int menuId;
		string removedPost;
		if (!job)
		{
			return;
		}
		reply = job.ui_menu;
		if (!reply)
		{
			reply = new MCPUiMenu();
		}
		menuId = -1;
		UiMenuId(reply.menu, menuId);
		FillUiMenuRead(reply, menuId);
		result = new MCPResult();
		result.id = job.id;
		result.tick_poll_sent = job.tick_poll_sent;
		result.tick_poll_callback = job.tick_poll_callback;
		result.tick_dispatch = job.tick_dispatch;
		result.ui_menu = reply;
		removedPost = job.ui_menu_removed;
		if (removedPost == "")
		{
			removedPost = "none";
		}
		if (job.error != "")
		{
			result.ok = false;
			result.error = job.error;
			if (!job.ui_menu_open)
			{
				Log("ui_menu_set menu=" + reply.menu + " before=" + reply.menu_id_before + " after=" + reply.menu_id_after + " ok=0 error=" + job.error + " removed=" + removedPost);
			}
			else
			{
				Log("ui_menu_set menu=" + reply.menu + " before=" + reply.menu_id_before + " after=" + reply.menu_id_after + " ok=0 error=" + job.error);
			}
		}
		else if (reply.open_after == job.ui_menu_open)
		{
			result.ok = true;
			if (!job.ui_menu_open)
			{
				Log("ui_menu_set menu=" + reply.menu + " before=" + reply.menu_id_before + " after=" + reply.menu_id_after + " ok=1 removed=" + removedPost);
			}
			else
			{
				Log("ui_menu_set menu=" + reply.menu + " before=" + reply.menu_id_before + " after=" + reply.menu_id_after + " ok=1");
			}
		}
		else if (job.ui_menu_open)
		{
			result.ok = false;
			result.error = "ui_menu_not_opened";
			Log("ui_menu_set menu=" + reply.menu + " before=" + reply.menu_id_before + " after=" + reply.menu_id_after + " ok=0 error=ui_menu_not_opened");
		}
		else
		{
			result.ok = false;
			result.error = "ui_menu_not_closed";
			Log("ui_menu_set menu=" + reply.menu + " before=" + reply.menu_id_before + " after=" + reply.menu_id_after + " ok=0 error=ui_menu_not_closed removed=" + removedPost);
		}
		PostResult(result);
	}

	// ui_map_set (d4b4): the MapWidget of the open map menu, found by
	// class and never by name, so a class a mod creates for MENU_MAP
	// keeps working. Vanilla MapMenu.Init finds its widget by the layout name
	// "Map" (mapmenu.c:66) and then calls SetScale and SetMapPos on it
	// (mapmenu.c:97-98); this search deliberately does not copy that
	// name lookup.
	protected MapWidget FindMapWidgetByClass(Widget root)
	{
		MapWidget found;
		Widget child;
		MapWidget hit;
		if (!root)
		{
			return null;
		}
		found = MapWidget.Cast(root);
		if (found)
		{
			return found;
		}
		child = root.GetChildren();
		while (child)
		{
			hit = FindMapWidgetByClass(child);
			if (hit)
			{
				return hit;
			}
			child = child.GetSibling();
		}
		return null;
	}

	// The open map menu and its MapWidget, or null on either absence.
	protected MapWidget UiMapWidget(UIManager ui, int menuId, out UIScriptedMenu menu)
	{
		menu = null;
		if (!ui)
		{
			return null;
		}
		menu = ui.FindMenu(menuId);
		if (!menu)
		{
			return null;
		}
		return FindMapWidgetByClass(menu.GetLayoutRoot());
	}

	protected void FillUiMapRead(MCPUiMap reply, MapWidget widget)
	{
		vector mapPos;
		reply.center_after.Clear();
		if (!widget)
		{
			reply.scale_after = 0.0;
			return;
		}
		reply.scale_after = widget.GetScale();
		mapPos = widget.GetMapPos();
		reply.center_after.Insert(mapPos[0]);
		reply.center_after.Insert(mapPos[2]);
	}

	protected bool UiMapMatches(MCPUiMap reply, MCPJob job)
	{
		float scaleDiff;
		float centerDx;
		float centerDz;
		if (job.ui_map_scale_set)
		{
			scaleDiff = reply.scale_after - job.ui_map_scale;
			if (scaleDiff < 0.0)
			{
				scaleDiff = -scaleDiff;
			}
			if (scaleDiff > 0.001 * job.ui_map_scale)
			{
				return false;
			}
		}
		if (job.ui_map_center_set)
		{
			if (!reply.center_after || reply.center_after.Count() != 2)
			{
				return false;
			}
			centerDx = reply.center_after.Get(0) - job.ui_map_center.Get(0);
			centerDz = reply.center_after.Get(1) - job.ui_map_center.Get(1);
			if (centerDx * centerDx + centerDz * centerDz >= 1.0)
			{
				return false;
			}
		}
		return true;
	}

	// ui_map_set (d4b4): set the scale and centre of the open 2D map, as
	// MapMenu.Init does with SetScale and SetMapPos (mapmenu.c:97-98),
	// and read GetScale and GetMapPos back. No camera, HUD or player
	// simulation is touched, and restore_gameplay does not close the map.
	protected bool DispatchUiMapSet(MCPCommand command, MCPResult result)
	{
		MissionGameplay mission;
		UIManager ui;
		UIScriptedMenu menu;
		MapWidget widget;
		MCPUiMap reply;
		MCPJob job;
		int menuId;
		int centerIndex;
		bool scaleSet;
		bool centerSet;
		bool badScale;
		bool badCenter;
		menuId = -1;
		UiMenuId("map", menuId);
		scaleSet = false;
		centerSet = false;
		badScale = false;
		badCenter = false;
		if (command.args && command.args.scale != MCP_ARG_FLOAT_UNSET)
		{
			scaleSet = true;
			if (!IsFiniteFloat(command.args.scale) || command.args.scale <= 0.0)
			{
				badScale = true;
			}
		}
		if (command.args && command.args.center && command.args.center.Count() != 0)
		{
			centerSet = true;
			if (command.args.center.Count() != 2)
			{
				badCenter = true;
			}
			else if (!IsFiniteFloat(command.args.center.Get(0)) || !IsFiniteFloat(command.args.center.Get(1)))
			{
				badCenter = true;
			}
		}
		if (!command.args || (!scaleSet && !centerSet) || badScale || badCenter)
		{
			result.ok = false;
			result.error = "bad_args";
			Log("ui_map_set ok=0 error=bad_args");
			return true;
		}
		if (!GetGame() || !GetGame().GetPlayer() || GetGame().IsDedicatedServer())
		{
			result.ok = false;
			result.error = "client_not_in_game";
			Log("ui_map_set ok=0 error=client_not_in_game");
			return true;
		}
		mission = MissionGameplay.Cast(GetGame().GetMission());
		if (!mission)
		{
			result.ok = false;
			result.error = "no_mission";
			Log("ui_map_set ok=0 error=no_mission");
			return true;
		}
		reply = new MCPUiMap();
		ui = GetGame().GetUIManager();
		if (!ui || !ui.IsMenuOpen(menuId))
		{
			result.ui_map = reply;
			result.ok = false;
			result.error = "ui_map_not_open";
			Log("ui_map_set ok=0 error=ui_map_not_open");
			return true;
		}
		widget = UiMapWidget(ui, menuId, menu);
		if (!widget)
		{
			if (menu)
			{
				reply.class_name = menu.ClassName();
			}
			result.ui_map = reply;
			result.ok = false;
			result.error = "ui_map_widget_missing";
			Log("ui_map_set ok=0 error=ui_map_widget_missing");
			return true;
		}
		reply.class_name = menu.ClassName();
		FillUiMapRead(reply, widget);
		reply.scale_before = reply.scale_after;
		reply.center_before.Clear();
		if (reply.center_after.Count() == 2)
		{
			reply.center_before.Insert(reply.center_after.Get(0));
			reply.center_before.Insert(reply.center_after.Get(1));
		}
		if (scaleSet)
		{
			widget.SetScale(command.args.scale);
		}
		if (centerSet)
		{
			widget.SetMapPos(Vector(command.args.center.Get(0), 0.0, command.args.center.Get(1)));
		}
		FillUiMapRead(reply, widget);
		job = new MCPJob();
		job.id = command.id;
		job.kind = "ui_map";
		job.ui_map = reply;
		job.ui_map_scale = command.args.scale;
		job.ui_map_scale_set = scaleSet;
		job.ui_map_center = new array<float>();
		if (command.args.center)
		{
			centerIndex = 0;
			while (centerIndex < command.args.center.Count())
			{
				job.ui_map_center.Insert(command.args.center.Get(centerIndex));
				centerIndex = centerIndex + 1;
			}
		}
		job.ui_map_center_set = centerSet;
		job.sample_start_s = m_JobRunner.GetElapsedS();
		job.deadline_s = job.sample_start_s + CAMERA_JOB_TIMEOUT_S;
		job.tick_poll_sent = result.tick_poll_sent;
		job.tick_poll_callback = result.tick_poll_callback;
		job.tick_dispatch = result.tick_dispatch;
		if (UiMapMatches(reply, job))
		{
			result.ui_map = reply;
			result.ok = true;
			Log("ui_map_set ok=1 class=" + reply.class_name);
			return true;
		}
		m_JobRunner.AddJob(job);
		return false;
	}

	protected bool ProcessUiMapJob(MCPJob job)
	{
		if (!job)
		{
			return false;
		}
		return m_JobRunner.GetElapsedS() > job.sample_start_s;
	}

	// dev_free_camera_set (fb-20261112-142535-beb3): DayZDiag's developer free
	// camera on or off without a keyboard, through the method its KC_DIVIDE key
	// calls. Vanilla 1.30 reading (P:/scripts/4_world/plugins):
	// - PluginKeyBinding binds KC_DIVIDE to PluginDeveloper.ToggleFreeCameraBackPos
	//   under DIAG_DEVELOPER (pluginbase/pluginkeybinding.c:60-66, :63) and calls it
	//   by name only while the physical key reads pressed (:132-185, :380-383).
	// - ToggleFreeCameraBackPos is DeveloperFreeCamera.FreeCameraToggle with
	//   teleport_player false (pluginbase/plugindeveloper.c:49-53): off when
	//   FreeDebugCamera.GetInstance() is active, on otherwise
	//   (pluginbase/plugindeveloper/developerfreecamera.c:6-16, :23-26). On is
	//   SetActive(true) (:36-50); off is SetActive(false) with no teleport
	//   (:52-74). Both also refresh the debug crosshair, under DEVELOPER only
	//   (:42-44, :63-67), which a DayZDiag build does not define.
	// - PluginDeveloper.GetInstance() is GetPlugin(PluginDeveloper)
	//   (plugindeveloper.c:26-29). The class has no define, but PluginManager.Init
	//   registers it with RegisterPluginDiag (pluginmanager.c:66), which registers
	//   under DIAG_DEVELOPER only (:249-256), and GetPlugin answers null for a type
	//   that is not registered (:327-348). The code that names it is therefore
	//   under DIAG_DEVELOPER, as MCP_DiagPlugins.c is, and a build without that
	//   define answers dev_free_camera_unavailable.
	// - FreeDebugCamera.GetInstance() is a native singleton
	//   (P:/scripts/3_game/entities/camera.c:84-90) that FreeCameraToggle reads
	//   with no null check (developerfreecamera.c:25).
	// The checks run in order and the first that fails answers without changing
	// anything. The bridge does not own this camera: the camera path,
	// m_ActiveCam, m_ActiveCamOwned, the player simulation, the HUD and the DOF
	// are left as they are, as the key leaves them, so a playing camera_path_play
	// is aborted by TickCameraPath's own check. When the read right after the
	// toggle does not show the requested state yet, a one-tick read job
	// (ProcessDevFreeCameraJob, not exclusive) reads it on the next OnTick.
	protected bool DispatchDevFreeCameraSet(MCPCommand command, MCPResult result)
	{
		FreeDebugCamera freeCam;
		MCPDevFreeCamera reply;
		MCPJob job;
		string unavailable;
		string requestedBit;
		bool requested;
		bool before;
		bool after;
		if (!command.args)
		{
			result.ok = false;
			result.error = "bad_args";
			Log("dev_free_camera_set requested=-1 before=-1 after=-1 ok=0 error=bad_args");
			return true;
		}
		requested = command.args.active;
		requestedBit = DevFreeCameraBit(requested);
		if (!GetGame() || !GetGame().GetPlayer() || GetGame().IsDedicatedServer())
		{
			result.ok = false;
			result.error = "client_not_in_game";
			Log("dev_free_camera_set requested=" + requestedBit + " before=-1 after=-1 ok=0 error=client_not_in_game");
			return true;
		}
		unavailable = "no_diag_developer";
#ifdef DIAG_DEVELOPER
		unavailable = "";
		if (!PluginDeveloper.GetInstance())
		{
			unavailable = "plugin_developer_missing";
		}
#endif
		freeCam = FreeDebugCamera.GetInstance();
		if (unavailable == "" && !freeCam)
		{
			unavailable = "free_debug_camera_missing";
		}
		if (unavailable != "")
		{
			result.ok = false;
			result.error = "dev_free_camera_unavailable";
			Log("dev_free_camera_set requested=" + requestedBit + " before=-1 after=-1 ok=0 error=dev_free_camera_unavailable reason=" + unavailable);
			return true;
		}
		// The bridge holds the free camera after camera_set free (ApplyFreeCamera)
		// and while a release hands off through it (BeginCameraHandoff).
		if (m_CameraHandoffPending || m_ActiveCam == freeCam)
		{
			result.ok = false;
			result.error = "dev_free_camera_bridge_owned";
			Log("dev_free_camera_set requested=" + requestedBit + " before=-1 after=-1 ok=0 error=dev_free_camera_bridge_owned");
			return true;
		}
		// A playing camera_path_play is not a job, so it does not refuse this call.
		if (HasExclusiveJob())
		{
			result.ok = false;
			result.error = "busy";
			Log("dev_free_camera_set requested=" + requestedBit + " before=-1 after=-1 ok=0 error=busy");
			return true;
		}
		before = freeCam.IsActive();
#ifdef DIAG_DEVELOPER
		if (before != requested)
		{
			PluginDeveloper.GetInstance().ToggleFreeCameraBackPos();
		}
#endif
		after = freeCam.IsActive();
		reply = new MCPDevFreeCamera();
		reply.active_before = before;
		reply.active_after = after;
		if (after != requested)
		{
			job = new MCPJob();
			job.id = command.id;
			job.kind = "dev_free_camera_set";
			job.args = command.args;
			job.dev_free_camera = reply;
			job.sample_start_s = m_JobRunner.GetElapsedS();
			job.deadline_s = job.sample_start_s + CAMERA_JOB_TIMEOUT_S;
			job.tick_poll_sent = result.tick_poll_sent;
			job.tick_poll_callback = result.tick_poll_callback;
			job.tick_dispatch = result.tick_dispatch;
			m_JobRunner.AddJob(job);
			return false;
		}
		result.dev_free_camera = reply;
		result.ok = true;
		Log("dev_free_camera_set requested=" + requestedBit + " before=" + DevFreeCameraBit(before) + " after=" + DevFreeCameraBit(after) + " ok=1");
		return true;
	}

	// One tick, as ProcessUiPauseJob: done on the first job-runner tick after
	// the dispatch. It only waits; PostDevFreeCameraJob reads.
	protected bool ProcessDevFreeCameraJob(MCPJob job)
	{
		if (!job)
		{
			return false;
		}
		return m_JobRunner.GetElapsedS() > job.sample_start_s;
	}

	protected void PostUiMapJob(MCPJob job)
	{
		MCPResult result;
		MCPUiMap reply;
		UIManager ui;
		UIScriptedMenu menu;
		MapWidget widget;
		int menuId;
		if (!job)
		{
			return;
		}
		reply = job.ui_map;
		if (!reply)
		{
			reply = new MCPUiMap();
		}
		menuId = -1;
		UiMenuId("map", menuId);
		if (GetGame())
		{
			ui = GetGame().GetUIManager();
			widget = UiMapWidget(ui, menuId, menu);
			if (widget)
			{
				FillUiMapRead(reply, widget);
			}
			if (menu)
			{
				reply.class_name = menu.ClassName();
			}
		}
		result = new MCPResult();
		result.id = job.id;
		result.tick_poll_sent = job.tick_poll_sent;
		result.tick_poll_callback = job.tick_poll_callback;
		result.tick_dispatch = job.tick_dispatch;
		result.ui_map = reply;
		if (job.error != "")
		{
			result.ok = false;
			result.error = job.error;
			Log("ui_map_set ok=0 error=" + job.error);
		}
		else if (UiMapMatches(reply, job))
		{
			result.ok = true;
			Log("ui_map_set ok=1 class=" + reply.class_name);
		}
		else
		{
			result.ok = false;
			result.error = "ui_map_not_set";
			Log("ui_map_set ok=0 error=ui_map_not_set class=" + reply.class_name);
		}
		PostResult(result);
	}

	protected void PostDevFreeCameraJob(MCPJob job)
	{
		FreeDebugCamera freeCam;
		MCPResult result;
		MCPDevFreeCamera reply;
		string requestedBit;
		string beforeBit;
		string afterBit;
		bool requested;
		bool after;
		if (!job)
		{
			return;
		}
		reply = job.dev_free_camera;
		if (!reply)
		{
			reply = new MCPDevFreeCamera();
		}
		requested = false;
		if (job.args)
		{
			requested = job.args.active;
		}
		after = reply.active_after;
		freeCam = FreeDebugCamera.GetInstance();
		if (freeCam)
		{
			after = freeCam.IsActive();
		}
		reply.active_after = after;
		result = new MCPResult();
		result.id = job.id;
		result.tick_poll_sent = job.tick_poll_sent;
		result.tick_poll_callback = job.tick_poll_callback;
		result.tick_dispatch = job.tick_dispatch;
		result.dev_free_camera = reply;
		requestedBit = DevFreeCameraBit(requested);
		beforeBit = DevFreeCameraBit(reply.active_before);
		afterBit = DevFreeCameraBit(after);
		if (job.error != "")
		{
			result.ok = false;
			result.error = job.error;
			Log("dev_free_camera_set requested=" + requestedBit + " before=" + beforeBit + " after=" + afterBit + " ok=0 error=" + job.error);
		}
		else if (after == requested)
		{
			result.ok = true;
			Log("dev_free_camera_set requested=" + requestedBit + " before=" + beforeBit + " after=" + afterBit + " ok=1");
		}
		else
		{
			result.ok = false;
			result.error = "dev_free_camera_not_switched";
			Log("dev_free_camera_set requested=" + requestedBit + " before=" + beforeBit + " after=" + afterBit + " ok=0 error=dev_free_camera_not_switched");
		}
		PostResult(result);
	}

	// "1" or "0" for a dev_free_camera_set log line: no bool is concatenated into
	// a string in this file (ui_focus converts its own the same way).
	protected string DevFreeCameraBit(bool value)
	{
		if (value)
		{
			return "1";
		}
		return "0";
	}

	// fb-20260822-191204-46b3: the only bridge URL is "http://127.0.0.1:<port>/",
	// the form the daemon and both installers write. It is the RestContext base
	// that "poll?..." and "result?..." are appended to, so the final "/" belongs
	// to it (see PollContextUrl). <port> is 1 to 5 ASCII digits (ToAscii
	// 48..57) worth 1..65535. Anything else, userinfo, path, query, fragment,
	// whitespace or backslash included, is refused. The same rule is in
	// MCPBridge.c.
	protected bool IsLoopbackBridgeUrl(string url)
	{
		string prefix = "http://127.0.0.1:";
		int prefixLength = prefix.Length();
		int digitCount = url.Length() - prefixLength - 1;
		int port = 0;
		int index = 0;
		int code = 0;
		string digit;

		if (digitCount < 1 || digitCount > 5)
		{
			return false;
		}

		if (!StringHasPrefix(url, prefix))
		{
			return false;
		}

		if (url.Substring(prefixLength + digitCount, 1) != "/")
		{
			return false;
		}

		while (index < digitCount)
		{
			digit = url.Substring(prefixLength + index, 1);
			code = digit.ToAscii();
			if (code < 48 || code > 57)
			{
				return false;
			}

			port = port * 10 + code - 48;
			index = index + 1;
		}

		if (port < 1 || port > 65535)
		{
			return false;
		}

		return true;
	}

	protected string GetPollVersion()
	{
		string gameVersion;
		string pollVersion;
		bool cacheVersion = true;

		if (m_PollVersion != "")
		{
			return m_PollVersion;
		}

		g_Game.GetVersion(gameVersion);
		if (gameVersion == "")
		{
			gameVersion = "unknown";
			cacheVersion = false;
		}
		pollVersion = MCP_BRIDGE_VERSION;
		pollVersion = pollVersion + "~";
		pollVersion = pollVersion + gameVersion;
		pollVersion = EncodeQueryValue(pollVersion);
		if (cacheVersion)
		{
			m_PollVersion = pollVersion;
		}
		return pollVersion;
	}

	protected string EncodeQueryValue(string value)
	{
		string encoded = "";
		string hexDigits = "0123456789ABCDEF";
		string character = "";
		int asciiCode = 0;
		int highNibble = 0;
		int lowNibble = 0;
		bool unreserved = false;
		int i = 0;
		while (i < value.Length())
		{
			character = value.Substring(i, 1);
			asciiCode = character.ToAscii();
			unreserved = false;
			if (asciiCode >= 65 && asciiCode <= 90)
			{
				unreserved = true;
			}
			else if (asciiCode >= 97 && asciiCode <= 122)
			{
				unreserved = true;
			}
			else if (asciiCode >= 48 && asciiCode <= 57)
			{
				unreserved = true;
			}
			else if (asciiCode == 45 || asciiCode == 46 || asciiCode == 95 || asciiCode == 126)
			{
				unreserved = true;
			}

			if (unreserved)
			{
				encoded = encoded + character;
			}
			else
			{
				if (asciiCode < 0 || asciiCode > 255)
				{
					asciiCode = 63;
				}
				highNibble = asciiCode / 16;
				lowNibble = asciiCode - (highNibble * 16);
				encoded = encoded + "%";
				encoded = encoded + hexDigits.Substring(highNibble, 1);
				encoded = encoded + hexDigits.Substring(lowNibble, 1);
			}

			i = i + 1;
		}

		return encoded;
	}

	protected void SuppressGameplay()
	{
		if (m_ControlsSuppressed)
		{
			return;
		}

		PlayerBase player = PlayerBase.Cast(GetGame().GetPlayer());
		MissionGameplay mission = MissionGameplay.Cast(GetGame().GetMission());
		if (!player || !mission)
		{
			return;
		}

		mission.PlayerControlDisable(INPUT_EXCLUDE_ALL);
		if (mission.GetHud())
		{
			mission.GetHud().Show(false);
		}
		m_ControlsSuppressed = true;
	}

	protected void PostWeaponActionJob(MCPJob job, string forcedError)
	{
		MCPResult result;
		string verb;
		if (!job)
		{
			return;
		}
		verb = "";
		if (job.weapon_action)
		{
			verb = job.weapon_action.verb;
		}
		MCPWeaponControl.FinishWatch(verb, job.generation);
		result = new MCPResult();
		result.id = job.id;
		result.tick_poll_sent = job.tick_poll_sent;
		result.tick_poll_callback = job.tick_poll_callback;
		result.tick_dispatch = job.tick_dispatch;
		result.weapon_action = job.weapon_action;
		if (forcedError != "")
		{
			result.ok = false;
			result.error = forcedError;
			PostResult(result);
			return;
		}
		if (job.error != "")
		{
			result.ok = false;
			result.error = job.error;
			PostResult(result);
			return;
		}
		result.ok = true;
		if (verb == "weapon_fire")
		{
			if (job.weapon_action)
			{
				result.accepted = job.weapon_action.accepted;
				result.error = job.weapon_action.reason;
			}
		}
		PostResult(result);
	}

	protected void PostInputTriggerJob(MCPJob job)
	{
		MCPResult result;
		if (!job)
		{
			return;
		}
		result = new MCPResult();
		result.id = job.id;
		result.tick_poll_sent = job.tick_poll_sent;
		result.tick_poll_callback = job.tick_poll_callback;
		result.tick_dispatch = job.tick_dispatch;
		result.input_trigger = job.input_trigger;
		if (job.error != "")
		{
			result.ok = false;
			result.error = job.error;
		}
		else
		{
			result.ok = true;
		}
		PostResult(result);
	}

	protected void PostInputOverrideJob(MCPJob job)
	{
		PostInputTriggerJob(job);
	}

	// The click or hold outlived its scheduled release by
	// INPUT_TRIGGER_JOB_SLACK_S: release the key now if this job still holds
	// it, then answer aborted with what released it.
	protected void PostInputTriggerTimeout(MCPJob job)
	{
		if (MCPInputTriggerControl.IsHeld() && MCPInputTriggerControl.Generation() == job.generation)
		{
			MCPInputTriggerControl.ReleaseAll("ttl");
		}
		if (job.input_trigger && MCPInputTriggerControl.WasReleased(job.generation))
		{
			FillInputTriggerRelease(job.input_trigger);
		}
		job.error = "aborted";
		PostInputTriggerJob(job);
	}

	// The override outlived its deadline (a hold its hold_s plus the slack, a
	// click WEAPON_READ_TIMEOUT_S, a press its TTL plus the slack): release
	// what this job still holds, then answer aborted with what released it.
	protected void PostInputOverrideTimeout(MCPJob job)
	{
		if (MCPInputOverrideControl.IsHeld() && MCPInputOverrideControl.Generation() == job.generation)
		{
			MCPInputOverrideControl.ReleaseAll("ttl");
		}
		if (job.input_trigger && MCPInputOverrideControl.WasReleased(job.generation))
		{
			FillInputOverrideRelease(job.input_trigger);
		}
		job.error = "aborted";
		PostInputOverrideJob(job);
	}

	protected void PostPlayerMoveJob(MCPJob job)
	{
		MCPResult result;
		if (!job)
		{
			return;
		}
		result = new MCPResult();
		result.id = job.id;
		result.tick_poll_sent = job.tick_poll_sent;
		result.tick_poll_callback = job.tick_poll_callback;
		result.tick_dispatch = job.tick_dispatch;
		result.player_move = job.player_move;
		if (job.error != "")
		{
			result.ok = false;
			result.error = job.error;
		}
		else
		{
			result.ok = true;
		}
		PostResult(result);
	}

	// The hold outlived hold_s by PLAYER_MOVE_JOB_SLACK_S: release the move now
	// if this job still owns it, then answer aborted with what released it.
	protected void PostPlayerMoveTimeout(MCPJob job)
	{
		if (MCPPlayerMoveControl.IsActive() && MCPPlayerMoveControl.Generation() == job.generation)
		{
			MCPPlayerMoveControl.ReleaseAll("ttl");
		}
		if (job.player_move && MCPPlayerMoveControl.WasReleased(job.generation))
		{
			FillPlayerMoveRelease(job.player_move);
		}
		job.error = "aborted";
		PostPlayerMoveJob(job);
	}

	protected void RestoreGameplay()
	{
		// Drops every override this bridge armed on gameplay. Same method for the
		// restore_gameplay command, vehicle get-in cleanup and shutdown. The
		// camera is not gameplay: ReleaseCamera drops it, and a playing
		// camera_path_play is stopped by the callers that run outside a job (the
		// restore_gameplay dispatch and Shutdown), never from a job (d026).
		MCPWeaponControl.ReleaseAll("cleared");
		MCPLookAtControl.Release("restore");
		// A held input_trigger key too. Shutdown releases first, as shutdown.
		MCPInputTriggerControl.ReleaseAll("restore");
		// And the input_override actions, the same way.
		MCPInputOverrideControl.ReleaseAll("restore");
		// And an active player_move, the same way.
		MCPPlayerMoveControl.ReleaseAll("restore");
		// Destructor cleanup can outlive CGame, whose destructor nulls g_Game.
		// Latched: this method has eight call sites and must not log per call.
		// Log reaches only Print, which needs no CGame, so the line survives the
		// teardown it reports.
		if (!GetGame())
		{
			if (!m_RestoreNoGameLogged)
			{
				m_RestoreNoGameLogged = true;
				Log("restore skipped: no game");
			}
			return;
		}

		PlayerBase player = PlayerBase.Cast(GetGame().GetPlayer());
		// f47b: while a camera handoff runs, the simulation stays off until
		// FinishCameraHandoff, even when a second restore lands meanwhile.
		if (player && m_PlayerSimulationDisabled && !m_CameraHandoffPending)
		{
			player.DisableSimulation(false);
			m_PlayerSimulationDisabled = false;
		}

		MissionGameplay mission = MissionGameplay.Cast(GetGame().GetMission());
		if (!mission)
		{
			return;
		}

		if (m_ControlsSuppressed)
		{
			mission.PlayerControlEnable(true);
			if (mission.GetHud())
			{
				mission.GetHud().Show(true);
			}
			m_ControlsSuppressed = false;
		}

		ReleaseGameFocus();
	}

	// RestoreGameplay covers simulation, controls and HUD and never the
	// camera, so the restore_gameplay command answered ok:1 with the view still
	// locked to the debug camera -- and camera_set has no off mode, so reconnecting
	// was the only way out. Shutdown already performed the full teardown; sharing
	// it is what stops the two paths drifting apart again.
	// Ownership is the subtlety: FreeDebugCamera is a singleton the bridge does not
	// own and is only deactivated, while the staticcamera built for
	// orient/lookat/matrix is owned and must also be deleted.
	// f47b: an active staticcamera is not dropped straight back to the player
	// view, which froze the render; BeginCameraHandoff passes the view through the
	// free camera first and OnTick finishes the release. Shutdown has no later
	// tick, so it still tears down at once.
	protected void ReleaseCamera()
	{
		ClearCameraDOF("release");
		if (!m_Shutdown)
		{
			// A release already handing off owns the free camera until it finishes.
			if (m_CameraHandoffPending)
			{
				return;
			}

			if (m_ActiveCam && m_ActiveCamOwned && m_ActiveCam.IsActive())
			{
				if (BeginCameraHandoff())
				{
					return;
				}
			}
		}

		FinishCameraHandoff();

		if (m_ActiveCam)
		{
			m_ActiveCam.SetActive(false);
		}

		// FreeDebugCamera is a singleton the bridge does not own. camera_set
		// free can leave it active after m_ActiveCam is cleared (f5a7-3 trap).
		FreeDebugCamera freeCam = FreeDebugCamera.GetInstance();
		if (freeCam)
		{
			freeCam.SetActive(false);
		}

		DeleteOwnedCamera();
	}

	// Windowed diag clients capture the OS mouse on join (f298). Resetting
	// game focus returns the cursor to the desktop without touching OS input.
	void ReleaseGameFocus()
	{
		if (!GetGame())
		{
			return;
		}

		Input input = GetGame().GetInput();
		if (!input)
		{
			return;
		}

		input.ResetGameFocus();
	}

	protected void DeleteOwnedCamera()
	{
		if (m_ActiveCam && m_ActiveCamOwned)
		{
			g_Game.ObjectDelete(m_ActiveCam);
		}
		m_ActiveCam = null;
		m_ActiveCamOwned = false;
	}

	// f47b: an active staticcamera dropped straight back to the player view left
	// the client render frozen on its last frame while camera_get read player,
	// and keeping the camera undeleted did not help (run 24cf553a); releasing
	// after camera_set free renders live. Vanilla CameraToolsMenu leaves its
	// staticcameras by activating FreeDebugCamera (cameratoolsmenu.c:506-508) and
	// the free camera is left later with SetActive(false)
	// (developerfreecamera.c:52-74). So: static off, free on at the same pose,
	// player simulation off as ApplyFreeCamera does; FinishCameraHandoff undoes it
	// CAMERA_HANDOFF_TICKS OnTick calls later. False when there is no free camera.
	protected bool BeginCameraHandoff()
	{
		FreeDebugCamera freeCam = FreeDebugCamera.GetInstance();
		if (!freeCam)
		{
			return false;
		}

		vector handoffPos = m_ActiveCam.GetPosition();
		vector handoffOri = m_ActiveCam.GetOrientation();
		m_ActiveCam.SetActive(false);
		freeCam.SetPosition(handoffPos);
		freeCam.SetOrientation(handoffOri);
		freeCam.SetActive(true);

		PlayerBase player = PlayerBase.Cast(GetGame().GetPlayer());
		if (player)
		{
			player.DisableSimulation(true);
			m_PlayerSimulationDisabled = true;
		}

		m_CameraHandoffCam = m_ActiveCam;
		m_CameraHandoffTicks = 0;
		m_CameraHandoffPending = true;
		// The free camera is what the client shows until the handoff finishes.
		m_ActiveCam = freeCam;
		m_ActiveCamOwned = false;
		return true;
	}

	protected void TickCameraHandoff()
	{
		if (!m_CameraHandoffPending)
		{
			return;
		}

		m_CameraHandoffTicks = m_CameraHandoffTicks + 1;
		if (m_CameraHandoffTicks >= CAMERA_HANDOFF_TICKS)
		{
			FinishCameraHandoff();
		}
	}

	// The release measured live after camera_set free: the free camera goes, the
	// player simulation comes back, then the deactivated staticcamera is deleted.
	// Runs from OnTick, from a camera_set apply that comes first, and at shutdown.
	protected void FinishCameraHandoff()
	{
		if (!m_CameraHandoffPending)
		{
			return;
		}

		m_CameraHandoffPending = false;
		m_CameraHandoffTicks = 0;

		FreeDebugCamera freeCam = FreeDebugCamera.GetInstance();
		if (freeCam)
		{
			freeCam.SetActive(false);
		}
		m_ActiveCam = null;
		m_ActiveCamOwned = false;

		// Shutdown can run after CGame is gone (see RestoreGameplay).
		PlayerBase player;
		if (GetGame())
		{
			player = PlayerBase.Cast(GetGame().GetPlayer());
		}
		if (player && m_PlayerSimulationDisabled)
		{
			player.DisableSimulation(false);
			m_PlayerSimulationDisabled = false;
		}

		if (m_CameraHandoffCam)
		{
			g_Game.ObjectDelete(m_CameraHandoffCam);
		}
		m_CameraHandoffCam = null;
	}

	protected void PostCommandError(MCPCommand command, string error)
	{
		MCPResult result = new MCPResult();
		result.id = command.id;
		result.ok = false;
		result.error = error;
		result.tick_poll_sent = m_TickPollSent;
		result.tick_poll_callback = m_TickPollCallback;
		result.tick_dispatch = m_Tick;
		PostResult(result);
	}

	protected void PostResult(MCPResult result)
	{
		if (!m_Configured || !m_Ctx)
		{
			return;
		}

		JsonSerializer serializer = new JsonSerializer();
		string body;
		bool serialized = serializer.WriteToString(result, false, body);
		if (!serialized)
		{
			Log("client result serialize failed id=" + result.id);
			return;
		}

		MCPClientResultCallback cb = AcquireResultCallback();
		m_CallbackRefs.Insert(cb);
		MCPClientRestHolder.Hold(cb);
		string resultRequest = "result?key=" + m_Key;
		if (m_PeerInstance != "")
		{
			resultRequest = resultRequest + "&inst=" + EncodeQueryValue(m_PeerInstance);
		}
		// Result JSON bytes submitted, not acknowledgements or HTTP overhead.
		m_CmdBytes = AddLoadCounter(m_CmdBytes, body.Length());
		m_Ctx.POST(cb, resultRequest, body);
		string okStr = "0";
		if (result.ok)
		{
			okStr = "1";
		}
		Log("client result posted id=" + result.id + " ok=" + okStr + " sent_tick=" + result.tick_poll_sent + " callback_tick=" + result.tick_poll_callback + " dispatch_tick=" + result.tick_dispatch);
	}

	// The server's free list (MCPBridge.c AcquireResultCallback), on the
	// client too. The 9/11 round counted 138/138, 50 and 394/394
	// MCPClientResultCallback instances alive on the client, one new per
	// result, against 1-4 on the server. Not measured: native RestApi seems
	// to keep every distinct callback until the mission is cleaned. Only
	// successful requests enter the list; each in-flight POST owns a
	// distinct callback in m_CallbackRefs, and the StartPoll reservation
	// bounds active + idle callbacks to MAX_CALLBACK_REFS.
	protected MCPClientResultCallback AcquireResultCallback()
	{
		MCPClientResultCallback cb;
		int last = -1;
		if (m_ResultCallbackPool)
		{
			last = m_ResultCallbackPool.Count() - 1;
		}
		if (last >= 0)
		{
			cb = m_ResultCallbackPool.Get(last);
			m_ResultCallbackPool.Remove(last);
			cb.AttachSink(m_RestSink);
		}
		else
		{
			cb = new MCPClientResultCallback(m_RestSink);
		}
		return cb;
	}

	void RecycleResultCallback(MCPClientResultCallback cb)
	{
		if (m_ResultCallbackPool && m_ResultCallbackPool.Count() < MAX_CALLBACK_REFS)
		{
			m_ResultCallbackPool.Insert(cb);
		}
	}

	void OnResultSuccess(string data, int dataSize)
	{
		Log("client result ack size=" + dataSize);
	}

	void OnResultError(int errorCode)
	{
		Log("client result post error=" + errorCode);
	}

	void OnResultTimeout()
	{
		Log("client result post timeout");
	}

	void ReleaseCallback(RestCallback cb)
	{
		int i;
		i = 0;
		if (m_CallbackRefs)
		{
			while (i < m_CallbackRefs.Count())
			{
				if (m_CallbackRefs.Get(i) == cb)
				{
					m_CallbackRefs.Remove(i);
					return;
				}

				i = i + 1;
			}
		}

		if (!m_PollCallbackRefs)
		{
			return;
		}

		i = 0;
		while (i < m_PollCallbackRefs.Count())
		{
			if (m_PollCallbackRefs.Get(i) == cb)
			{
				m_PollCallbackRefs.Remove(i);
				return;
			}

			i = i + 1;
		}
	}

	// Lease close census (§2.6): state, not jobs. A controller still active
	// after its stop step is residue naming that controller.
	protected void AddCloseEntry(MCPLeaseCloseCensus census, string name, bool active, string reason)
	{
		MCPLeaseCloseEntry entry = new MCPLeaseCloseEntry();
		entry.name = name;
		if (active)
		{
			entry.state = "residue";
			entry.reason = reason;
		}
		else
		{
			entry.state = "clean";
			entry.reason = "";
		}

		census.entries.Insert(entry);
	}

	protected void AddCloseDebt(MCPLeaseCloseCensus census, string name, bool active, string reason)
	{
		if (!active)
		{
			AddCloseEntry(census, name, false, "");
			return;
		}

		MCPLeaseCloseEntry entry = new MCPLeaseCloseEntry();
		entry.name = name;
		entry.state = "unverified";
		entry.reason = reason;
		census.entries.Insert(entry);
	}

	protected bool LeaseCloseCensusSettled(MCPLeaseCloseCensus census)
	{
		if (!census)
		{
			return false;
		}

		int i = 0;
		while (i < census.entries.Count())
		{
			if (census.entries.Get(i).state == "residue")
			{
				return false;
			}

			i = i + 1;
		}

		return true;
	}

	protected bool LeaseCloseCensusClean(MCPLeaseCloseCensus census)
	{
		if (!census)
		{
			return false;
		}

		int i = 0;
		while (i < census.entries.Count())
		{
			if (census.entries.Get(i).state != "clean")
			{
				return false;
			}

			i = i + 1;
		}

		return true;
	}

	protected MCPLeaseCloseCensus BuildLeaseCloseCensus(MCPArgs closeArgs)
	{
		MCPLeaseCloseCensus census = new MCPLeaseCloseCensus();
		census.peer = "client";
		if (closeArgs)
		{
			census.generation = closeArgs.close_generation;
			census.lease_id = closeArgs.close_lease_id;
		}

		PlayerBase player = PlayerBase.Cast(GetGame().GetPlayer());
		if (player)
		{
			int closeNetLow = 0;
			int closeNetHigh = 0;
			player.GetNetworkID(closeNetLow, closeNetHigh);
			census.net_low = closeNetLow;
			census.net_high = closeNetHigh;
			census.conn_gen = player.MCPConnGenValue();
		}

		census.move_floor = MCPPlayerMoveControl.Generation();
		census.weapon_floor = MCPWeaponControl.CloseRequestFloor();
		census.look_floor = MCPLookAtControl.CloseFloor();
		AddCloseEntry(census, "vehicle_drive", MCPCarDrive.s_Active, "vehicle_drive");
		AddCloseEntry(census, "input_trigger", MCPInputTriggerControl.IsHeld(), "input_trigger");
		AddCloseEntry(census, "input_override", MCPInputOverrideControl.IsHeld(), "input_override");
		bool moveActive = MCPPlayerMoveControl.IsActive();
		if (MCPPlayerMoveControl.ServerReleasePending())
		{
			moveActive = true;
		}

		AddCloseEntry(census, "player_move", moveActive, "player_move");
		AddCloseEntry(census, "weapon", MCPWeaponControl.IsBusy(), "weapon");
		bool lookActive = MCPLookAtControl.IsActive();
		if (MCPLookAtControl.ServerReleasePending())
		{
			lookActive = true;
		}

		AddCloseEntry(census, "look_at", lookActive, "look_at");
		bool stanceActive = false;
		if (player && player.MCPStanceActiveNow())
		{
			stanceActive = true;
		}

		AddCloseEntry(census, "player_stance", stanceActive, "player_stance");
		bool cameraActive = false;
		if (m_ActiveCam || m_CameraHandoffPending)
		{
			cameraActive = true;
		}

		AddCloseEntry(census, "camera", cameraActive, "camera");
		// §4 #263: the path itself, after the stop above. A path that is
		// still playing is residue the observer re-reads.
		bool cameraPathPlaying = false;
		if (m_CameraPath && m_CameraPath.IsPlaying())
		{
			cameraPathPlaying = true;
		}

		AddCloseEntry(census, "camera_path", cameraPathPlaying, "camera_path");
		// §4 #266: only the emote actor_emote started counts, read through
		// MCP_IsEmoteLive (playing, pending, surrender or queued launcher),
		// not m_bEmoteIsPlaying alone.
		bool emoteActive = false;
		if (m_MCPEmoteStarted)
		{
			EmoteManager closeEmotes;
			if (player)
			{
				closeEmotes = player.GetEmoteManager();
			}

			if (!closeEmotes || closeEmotes.MCP_IsEmoteLive())
			{
				emoteActive = true;
			}
			else
			{
				m_MCPEmoteStarted = false;
			}
		}

		AddCloseEntry(census, "emote", emoteActive, "emote");
		AddCloseEntry(census, "player_simulation", m_PlayerSimulationDisabled, "player_simulation");
		AddCloseEntry(census, "controls_hud", m_ControlsSuppressed, "controls_hud");
		bool dialogOpen = false;
		if (m_Dialog && m_Dialog.IsOpen())
		{
			dialogOpen = true;
		}

		AddCloseEntry(census, "dialog", dialogOpen, "dialog");
		bool previewSet = false;
		if (m_UiPreviewRoot)
		{
			previewSet = true;
		}

		AddCloseEntry(census, "ui_preview", previewSet, "ui_preview");
		// §2.6 C14: after StopLeaseClosePause, the pause ui_pause queued and
		// still queued, or the pause menu it opened and still open (under a
		// submenu too, uimanager.c:160), is residue the 25 s observer
		// re-reads. A pause MCP neither queued nor opened is not counted.
		bool pauseActive = false;
		if (m_MCPPauseQueued || m_MCPPauseMenu)
		{
			MissionGameplay closeMission = MissionGameplay.Cast(GetGame().GetMission());
			if (closeMission)
			{
				if (m_MCPPauseQueued && closeMission.MCP_IsPauseQueued())
				{
					pauseActive = true;
				}

				UIManager closeUi = GetGame().GetUIManager();
				if (m_MCPPauseMenu && closeUi && closeUi.FindMenu(MENU_INGAME) == m_MCPPauseMenu)
				{
					pauseActive = true;
				}
			}
		}

		AddCloseEntry(census, "ui_pause", pauseActive, "ui_pause");
		// E3 (d4b4): after StopLeaseCloseMap, the map ui_menu_set opened
		// and still open is residue the 25 s observer re-reads. A map
		// the player or a mod opened is not MCP's and is not counted.
		bool mapActive = false;
		if (m_MCPMapMenu)
		{
			UIManager closeMapUi = GetGame().GetUIManager();
			if (closeMapUi && closeMapUi.FindMenu(MENU_MAP) == m_MCPMapMenu)
			{
				mapActive = true;
			}
		}

		AddCloseEntry(census, "ui_menu", mapActive, "ui_menu");
		// §2.9: the client half reads the action manager, not the job, so a
		// Take that cleared the hold control cannot make this row clean.
		bool holdActive = MCPHoldControl.IsActive();
		if (player)
		{
			ActionManagerClient holdManager = ActionManagerClient.Cast(player.GetActionManager());
			if (holdManager && holdManager.MCP_HoldBusy())
			{
				holdActive = true;
			}
		}

		AddCloseEntry(census, "action_hold", holdActive, "action_hold");
		// §2.9: interrupt/START debt of this client process, per §2.7 types.
		AddCloseDebt(census, "action_input_in_flight", MCPHoldControl.InputInFlight(), "action_input_in_flight");
		bool jobsActive = false;
		if (m_JobRunner && m_JobRunner.CountExcluding("lease_close") - m_JobRunner.CountOfKind("client_perf") > 0)
		{
			jobsActive = true;
		}

		AddCloseEntry(census, "jobs", jobsActive, "jobs");
		bool samplerActive = false;
		if (MCPVehicleTrace.IsActive() || MCPAnimTimeline.IsActive() || MCPPlayerTrace.IsActive())
		{
			samplerActive = true;
		}

		AddCloseEntry(census, "samplers", samplerActive, "samplers");
		if (census.conn_gen == 0)
		{
			AddCloseEntry(census, "conn_gen", true, "conn_gen_unknown");
		}

		if (LeaseCloseCensusClean(census))
		{
			census.state = "clean";
		}
		else
		{
			census.state = "residue";
		}

		return census;
	}

	protected void PostLeaseCloseJob(MCPJob job, bool timedOut)
	{
		MCPResult result = new MCPResult();
		result.id = job.id;
		result.ok = true;
		MCPLeaseCloseCensus census = BuildLeaseCloseCensus(job.args);
		if (timedOut && !LeaseCloseCensusSettled(census))
		{
			AddCloseEntry(census, "observer", true, "observer_timeout");
			census.state = "residue";
		}

		result.lease_close = census;
		result.tick_poll_sent = job.tick_poll_sent;
		result.tick_poll_callback = job.tick_poll_callback;
		result.tick_dispatch = job.tick_dispatch;
		PostResult(result);
	}

	// §4 #266: the mark lives exactly as long as the emote it names.
	// Without this, an emote that ended after its job (by wait_s, or a
	// request the server refused) leaves the mark on, and a later foreign
	// emote would be ended and counted by the close. No player or no
	// manager keeps the mark: nothing can be read either way.
	protected void MaintainMCPEmoteStarted()
	{
		PlayerBase player;
		EmoteManager emotes;
		if (!m_MCPEmoteStarted)
		{
			return;
		}

		player = PlayerBase.Cast(GetGame().GetPlayer());
		if (player)
		{
			emotes = player.GetEmoteManager();
		}

		if (!emotes)
		{
			return;
		}

		if (!emotes.MCP_IsEmoteLive())
		{
			m_MCPEmoteStarted = false;
		}
	}

	// §4 #266: end the emote actor_emote started if it still plays. An
	// emote MCP did not start is neither ended nor counted. The end is
	// async: the census below and the 25 s observer read MCP_IsEmoteLive
	// until it stops.
	protected void StopLeaseCloseEmote()
	{
		PlayerBase player;
		EmoteManager emotes;
		if (!m_MCPEmoteStarted)
		{
			return;
		}

		player = PlayerBase.Cast(GetGame().GetPlayer());
		if (!player)
		{
			return;
		}

		emotes = player.GetEmoteManager();
		if (!emotes)
		{
			return;
		}

		emotes.MCP_CancelQueuedEmote();
		if (!emotes.MCP_IsEmoteLive())
		{
			m_MCPEmoteStarted = false;
			return;
		}

		emotes.MCP_RequestEmoteEnd();
	}

	// §2.6 C14: each ui_pause mark lives as long as the pause it names, as
	// m_MCPEmoteStarted does (MaintainMCPEmoteStarted). A queued pause that
	// vanilla then opened (missiongameplay.c:308-311, :1331) makes the open
	// pause menu MCP's. MCP's menu stops being MCP's once it is not the open
	// MENU_INGAME, even when the person's Continue and Esc replace it
	// between two ticks (PX6 a). No mission or UI manager: both fall.
	protected void MaintainMCPPause()
	{
		MissionGameplay mission;
		UIManager ui;
		if (!m_MCPPauseQueued && !m_MCPPauseMenu)
		{
			return;
		}

		if (GetGame())
		{
			mission = MissionGameplay.Cast(GetGame().GetMission());
			ui = GetGame().GetUIManager();
		}

		if (!mission || !ui)
		{
			m_MCPPauseQueued = false;
			m_MCPPauseMenu = null;
			return;
		}

		if (m_MCPPauseQueued && !mission.MCP_IsPauseQueued())
		{
			m_MCPPauseQueued = false;
			m_MCPPauseMenu = ui.FindMenu(MENU_INGAME);
		}

		if (m_MCPPauseMenu && ui.FindMenu(MENU_INGAME) != m_MCPPauseMenu)
		{
			m_MCPPauseMenu = null;
		}
	}

	// E1 (d4b4): the map mark lives as long as the menu it names, as
	// the ui_pause marks do (MaintainMCPPause). A tool-opened map the
	// player closes with Esc drops the mark here; what its open left
	// behind then stays (the brief's known limit, for the PR).
	protected void MaintainMCPMapMenu()
	{
		UIManager ui;
		if (!m_MCPMapMenu)
		{
			return;
		}

		if (GetGame())
		{
			ui = GetGame().GetUIManager();
		}

		if (!ui || ui.FindMenu(MENU_MAP) != m_MCPMapMenu)
		{
			m_MCPMapMenu = null;
		}
	}

	// §2.6 C14 (PX3 a, PX6 a): the close cancels the pause ui_pause queued,
	// which vanilla would otherwise open under the next lease once loading
	// or the respawn ends (missiongameplay.c:308-311; Continue() leaves the
	// queue, :1334-1348), and closes the pause menu ui_pause opened with the
	// mission's Continue(), as ContinueStartPauseMenu does, only while that
	// same menu is on top: a submenu above it means someone is in it, and a
	// pause menu the person opened after it is another instance. A pause MCP
	// neither queued nor opened is neither touched nor counted.
	protected void StopLeaseClosePause()
	{
		MissionGameplay mission;
		UIManager ui;
		UIScriptedMenu menu;
		if (!m_MCPPauseQueued && !m_MCPPauseMenu)
		{
			return;
		}

		if (GetGame())
		{
			mission = MissionGameplay.Cast(GetGame().GetMission());
		}

		if (!mission)
		{
			return;
		}

		if (m_MCPPauseQueued)
		{
			mission.MCP_CancelQueuedPause();
			m_MCPPauseQueued = false;
		}

		if (!m_MCPPauseMenu)
		{
			return;
		}

		ui = GetGame().GetUIManager();
		if (!ui)
		{
			return;
		}

		menu = ui.GetMenu();
		if (!menu || menu != m_MCPPauseMenu)
		{
			return;
		}

		mission.Continue();
	}

	// E3 (d4b4): the lease close closes the map ui_menu_set opened, as
	// ui_menu_set("map", false) does: CloseMapMenu (mapmenu.c:332-367)
	// on the FindMenu(MENU_MAP) instance that is still m_MCPMapMenu,
	// then the E1 cleanup of whatever that call left of the opening's
	// excludes and restriction (mapmenu.c:352-364), queried with
	// IsInputExcludeActive (missiongameplay.c:1135) and
	// IsInputRestrictionActive (missiongameplay.c:1141). A map the
	// player or a mod opened is another instance and is not touched.
	// The mark falls only once FindMenu (uimanager.c:160) no longer
	// returns this instance: Close() (uiscriptedmenu.c:31) may take
	// effect on a later tick and a subclass CloseMapMenu override may
	// keep the menu open, so clearing the mark here unconditionally
	// would make the census below read clean over a map still open.
	protected void StopLeaseCloseMap()
	{
		MissionGameplay mission;
		UIManager ui;
		MapMenu mapMenu;
		if (!m_MCPMapMenu)
		{
			return;
		}

		if (GetGame())
		{
			mission = MissionGameplay.Cast(GetGame().GetMission());
		}

		if (!mission)
		{
			return;
		}

		ui = GetGame().GetUIManager();
		if (!ui)
		{
			return;
		}

		mapMenu = MapMenu.Cast(ui.FindMenu(MENU_MAP));
		if (!mapMenu || mapMenu != m_MCPMapMenu)
		{
			return;
		}

		mapMenu.CloseMapMenu();
		if (mission.IsInputExcludeActive("map"))
		{
			mission.RemoveActiveInputExcludes({"map"});
		}

		if (mission.IsInputRestrictionActive(EInputRestrictors.MAP))
		{
			mission.RemoveActiveInputRestriction(EInputRestrictors.MAP);
		}

		if (ui.FindMenu(MENU_MAP) != m_MCPMapMenu)
		{
			m_MCPMapMenu = null;
		}
	}

	// §2.6 stop steps, in Shutdown's order, without the bridge teardown.
	protected bool DispatchLeaseCloseClient(MCPCommand command, MCPResult result)
	{
		if (m_Dialog && m_Dialog.IsOpen())
		{
			m_Dialog.FinishLeaseClosed();
		}

		if (m_UiPreviewRoot)
		{
			m_UiPreviewRoot.Unlink();
			m_UiPreviewRoot = null;
		}

		MCPCarDrive.Clear();
		MCPInputTriggerControl.ReleaseAll("shutdown");
		MCPInputOverrideControl.ReleaseAll("shutdown");
		MCPPlayerMoveControl.ReleaseAll("shutdown");
		// §4 #263: stop the playing camera path before gameplay and the
		// camera are restored, as restore_gameplay does. The census below
		// then reads the path itself, not a job.
		StopCameraPath();
		RestoreGameplay();
		ReleaseCamera();
		MCPHoldControl.Shutdown("shutdown");
		MCPVehicleTrace.Abort("shutdown");
		MCPAnimTimeline.Abort("shutdown");
		MCPPlayerTrace.Abort("shutdown");
		StopLeaseCloseEmote();
		if (m_JobRunner)
		{
			m_JobRunner.AbortAll(this);
		}

		// §2.6 C14: after AbortAll, so an open ui_pause job answers once,
		// and before the census.
		StopLeaseClosePause();
		// E3 (d4b4): alongside it, close the map ui_menu_set opened,
		// before the census reads it.
		StopLeaseCloseMap();
		PlayerBase stanceClosePlayer = PlayerBase.Cast(GetGame().GetPlayer());
		if (stanceClosePlayer)
		{
			stanceClosePlayer.MCPStanceCancel("lease_close");
		}
		MCPLeaseCloseCensus census = BuildLeaseCloseCensus(command.args);
		if (LeaseCloseCensusSettled(census))
		{
			result.ok = true;
			result.lease_close = census;
			return true;
		}

		MCPJob job = new MCPJob();
		job.id = command.id;
		job.kind = "lease_close";
		job.args = command.args;
		job.tick_poll_sent = result.tick_poll_sent;
		job.tick_poll_callback = result.tick_poll_callback;
		job.tick_dispatch = result.tick_dispatch;
		job.deadline_s = m_JobRunner.GetElapsedS() + 25.0;
		m_JobRunner.AddJob(job);
		return false;
	}

	void Shutdown()
	{
		// ShutdownInstance calls here, then releasing m_Instance runs our destructor.
		// The two lines are the only in-engine evidence this guard fired: the first
		// entry alone means no re-entry happened, both mean the second was refused.
		if (m_Shutdown)
		{
			if (!m_ShutdownReentryLogged)
			{
				m_ShutdownReentryLogged = true;
				Log("shutdown re-entered");
			}
			return;
		}
		m_Shutdown = true;
		Log("shutdown first entry");
		if (m_Dialog && m_Dialog.IsOpen())
		{
			m_Dialog.FinishDisconnected();
		}

		// MissionGameplay.c only shuts down from its destructor; OnMissionStart /
		// OnUpdate own the ticks. Our destructor may call Shutdown again (guard above).
		// Keep m_Configured until the first terminal POST. No reset() runs
		// here or elsewhere in teardown: it clears pending REST requests
		// (restapi.c:130-133) while a GET or POST can still be in flight.
		// RestApi is process-scoped and can finish an already-pushed
		// request; its callback is held in 4_World until it completes.
		if (m_DialogJob && m_DialogJob.dialog && m_DialogJob.dialog.state != "")
		{
			PostUiDialogJob(m_DialogJob);
			Log("client shutdown posted dialog terminal; rest reset skipped");
		}

		// The preview root outlives the mission otherwise: the workspace survives
		// a mission change and the next one would start with a stale tree on top.
		if (m_UiPreviewRoot)
		{
			m_UiPreviewRoot.Unlink();
			m_UiPreviewRoot = null;
		}

		if (m_Dialog)
		{
			m_Dialog.DestroyHost();
			m_Dialog.SetSink(null);
			m_Dialog.SetResultTarget(null);
			m_Dialog = null;
		}

		m_DialogSink = null;
		m_DialogJob = null;
		m_DialogHostTried = false;
		MCPVehicleTrace.Abort("shutdown");
		MCPAnimTimeline.Abort("shutdown");
		MCPPlayerTrace.Abort("shutdown");
		MCPCarDrive.Clear();
		// Before RestoreGameplay, so the held key's release names shutdown.
		MCPInputTriggerControl.ReleaseAll("shutdown");
		// Likewise the held input_override actions.
		MCPInputOverrideControl.ReleaseAll("shutdown");
		// Likewise for an active player_move, with one last best-effort send of
		// its server release before the mission goes.
		MCPPlayerMoveControl.ShutdownRelease();
		// The watch of a player_teleport on foot: its pending unlink has no next
		// tick here.
		MCPTeleportReleaseControl.Shutdown();
		// A playing camera_path_play ends with the mission (d026).
		StopCameraPath();
		RestoreGameplay();
		// m_Shutdown is already set, so this finishes any camera handoff and
		// deactivates and deletes at once (f47b).
		ReleaseCamera();

		// Post the hold terminal before detaching result callbacks. PostResult
		// inserts a new callback; doing that after DetachSink would keep
		// a sink on a callback the shutdown pass never cleared.
		if (m_ActionHoldCommandId >= 0)
		{
			MCPCommand holdCommand = new MCPCommand();
			holdCommand.cmd = "action_hold";
			if (holdCommand.cmd == "action_hold")
			{
				MCPHoldControl.Shutdown("shutdown");
				MCPJob holdJob = new MCPJob();
				holdJob.id = m_ActionHoldCommandId;
				PostActionHoldJob(holdJob);
				m_ActionHoldCommandId = -1;
			}
		}

		// A running client_perf answers timeout before the sink goes, so the
		// tool does not wait out its own deadline for a mission that ended.
		if (m_JobRunner)
		{
			m_JobRunner.AbortKind(this, "client_perf");
		}

		// Disconnect the sink after the terminal POSTs: a callback that
		// completes from here on only drops itself from the 4_World holder.
		if (m_RestSink)
		{
			m_RestSink.Disconnect();
		}

		// A completed cached callback is absent from m_PollCallbackRefs.
		if (m_PollCallback)
		{
			m_PollCallback.DetachSink();
		}

		// Break the callback->sink->bridge link before contexts are
		// dropped, so a never-completing GET cannot keep a live sink
		// pointer that pins the bridge across missions. The 4_World
		// holder keeps each in-flight callback until it completes.
		int i;
		if (m_PollCallbackRefs)
		{
			i = 0;
			while (i < m_PollCallbackRefs.Count())
			{
				MCPClientPollCallback pollCb = MCPClientPollCallback.Cast(m_PollCallbackRefs.Get(i));
				if (pollCb)
				{
					pollCb.DetachSink();
				}

				i = i + 1;
			}
		}

		if (m_CallbackRefs)
		{
			i = 0;
			while (i < m_CallbackRefs.Count())
			{
				MCPClientResultCallback resultCb = MCPClientResultCallback.Cast(m_CallbackRefs.Get(i));
				if (resultCb)
				{
					resultCb.DetachSink();
				}

				i = i + 1;
			}
		}

		// After the terminal POSTs above, which take their callbacks from
		// it. Idle callbacks were already detached in OnSuccess.
		if (m_ResultCallbackPool)
		{
			m_ResultCallbackPool.Clear();
		}
		m_ResultCallbackPool = null;

		// No reset() on either context, terminal POST or not: a poll GET
		// or a result POST can still be in flight, and GetRestContext
		// hands the same process-scoped context to the next mission.
		m_PollCtx = null;

		if (m_Ctx)
		{
			m_Ctx = null;
		}

		// The holder, not these arrays, keeps in-flight callbacks now.
		if (m_PollCallbackRefs)
		{
			m_PollCallbackRefs.Clear();
		}

		// Contexts already nulled above. Drop the live poll pointer after
		// teardown so a shared-ctx terminal POST path does not leave it set.
		m_PollCallback = null;

		if (m_CallbackRefs)
		{
			m_CallbackRefs.Clear();
		}

		if (m_Pending)
		{
			m_Pending.Clear();
		}

		if (m_JobRunner)
		{
			m_JobRunner.Clear();
		}

		m_Configured = false;
		m_PollInFlight = false;
		m_PollVersion = "";
		m_Accum = 0.0;
		m_Backoff = 0.0;
		// Log only. G1b run 1792c310: a full exit still printed Leaked
		// MCPClientPollCallback/MCPClientResultCallback (1x). This count is what
		// the holder keeps at this point: 0 and the lines still printed means the
		// engine, not a request in flight, keeps the two instances.
		Log("shutdown rest holder in_flight=" + MCPClientRestHolder.Count());
	}

	protected void Log(string message)
	{
		Print("[MCP-CLIENT] " + message);
	}
};
