// Above ERPCs.RPC_END (erpcs.c:207). DIAG_DEVELOPER shifts that enum; this does not.
const int MCP_RPC_HANDS_TAKE = 78541063;
// hands_attach's server-to-owner request (fb-20261011-215405-9608).
const int MCP_RPC_HANDS_ATTACH = 78541067;
// ScriptInputUserData types of the owner's weapon_fire and weapon_raise.
// Vanilla INPUT_UDT_* are 1..16 (_constants.c:2-19); these sit far above
// them, beside MCP_RPC_HANDS_TAKE, so the small ids of other mods miss them.
const int MCP_INPUT_UDT_WEAPON_FIRE = 78541064;
const int MCP_INPUT_UDT_WEAPON_RAISE = 78541065;

// EEFired is an engine event on the side that simulates the shot
// (weapon_base.c:341). Particles run only when not a dedicated server;
// the obsolete health path was gated on IsServer. Script ints do not
// replicate, and weapon_state reads the server entity, so only the
// server tally is meaningful. Increment is a field add: no alloc per shot.
modded class Weapon_Base
{
	protected int m_MCPShotCount;

	override void EEFired(int muzzleType, int mode, string ammoType)
	{
		super.EEFired(muzzleType, mode, ammoType);
		if (!GetGame())
		{
			return;
		}
		if (!GetGame().IsServer())
		{
			return;
		}
		m_MCPShotCount = m_MCPShotCount + 1;
	}

	int MCPShotCount()
	{
		return m_MCPShotCount;
	}
}

// Client-only weapon overrides. ENABLED raise always has a deadline.
// ONE_FRAME aim is forced DISABLED after the command tick that consumes
// it, and again on restore, death, a player change, or a replacement.
// Fire is not an override: WeaponManager.Fire runs from CommandHandler
// (weapon_base.c:291 allows ProcessWeaponEvent only there or in HandleWeapons).
// HandleWeapons itself runs before this script, and a true return from
// ModCommandHandlerInside aborts the rest (dayzplayerimplement.c:2410),
// so the shot is consumed after super.
// WeaponManager.Fire only processes the event on this peer
// (weaponmanager.c:485-502), and nothing shows the raise override reaches
// the server, which fires from its own HandleWeapons
// (dayzplayerimplement.c:1148-1157). In multiplayer both requests also go
// to the server as ScriptInputUserData, as the weapon lift does
// (playerbase.c:8446-8458); PlayerBase below applies them there.
class MCPWeaponControl
{
	// Same deadman as vehicle_control (3s / 30s). 3s is past the 0.2s raise
	// blend and short enough that a dropped client does not leave the weapon up.
	static const float RAISE_DEFAULT_TTL_S = 3.0;
	static const float RAISE_MAX_TTL_S = 30.0;
	// Cap on the float passed to OverrideAimChangeX/Y. Those protos name no
	// unit. GetAimChange is radians (human.c:31). 3.141593 is pi rounded up
	// so one call cannot exceed a half-turn if the engine uses that unit.
	static const float AIM_CHANGE_ABS_MAX = 3.141593;

	static int s_SimTick;
	// CommandHandler ticks of the local player, with or without a weapon
	// action in flight. MCPInputOverrideControl times its click on this one.
	static int s_HandlerTick;
	// Lease-close weapon floor: every raise/fire request id the client wrote.
	static int s_CloseRequestId;
	static bool s_AwaitTick;

	static bool s_RaiseArmed;
	static float s_RaiseDeadlineS;
	static PlayerBase s_RaisePlayer;
	static int s_RaiseGen;
	static string s_RaiseAbort;

	static bool s_AimOutstanding;
	static PlayerBase s_AimPlayer;
	static int s_AimGen;
	static int s_AimSimAt;
	static string s_AimAbort;

	static bool s_FirePending;
	static bool s_FireDone;
	static bool s_FireAccepted;
	static PlayerBase s_FirePlayer;
	static int s_FireGen;
	static int s_FireSimAt;
	static string s_FireReason;
	static string s_FireAbort;

	static bool s_SightsWatch;
	static PlayerBase s_SightsPlayer;
	static int s_SightsGen;
	static string s_SightsAbort;

	static bool IsBusy()
	{
		if (s_RaiseArmed)
		{
			return true;
		}
		if (s_AimOutstanding)
		{
			return true;
		}
		if (s_FirePending)
		{
			return true;
		}
		if (s_SightsWatch)
		{
			return true;
		}
		if (s_AwaitTick)
		{
			return true;
		}
		return false;
	}

	static int SimTick()
	{
		return s_SimTick;
	}

	static int HandlerTick()
	{
		return s_HandlerTick;
	}

	static void CountHandlerTick()
	{
		s_HandlerTick = s_HandlerTick + 1;
	}

	static float RaiseDeadlineS()
	{
		return s_RaiseDeadlineS;
	}

	static bool FireAccepted()
	{
		return s_FireAccepted;
	}

	static string FireReason()
	{
		return s_FireReason;
	}

	static int CloseRequestFloor()
	{
		return s_CloseRequestId;
	}

	// The connection generation of this client's own body (§2.5), as
	// MCPPlayerMoveControl.KnownConnGen reads it; 0 = none.
	static int KnownConnGen()
	{
		if (!GetGame())
		{
			return 0;
		}

		PlayerBase localPlayer = PlayerBase.Cast(GetGame().GetPlayer());
		if (!localPlayer)
		{
			return 0;
		}

		return localPlayer.MCPConnGenValue();
	}

	static int Generation(string verb)
	{
		if (verb == "weapon_raise")
		{
			return s_RaiseGen;
		}
		if (verb == "weapon_aim")
		{
			return s_AimGen;
		}
		if (verb == "weapon_fire")
		{
			return s_FireGen;
		}
		if (verb == "weapon_sights")
		{
			return s_SightsGen;
		}
		return -1;
	}

	static string Abort(string verb)
	{
		if (verb == "weapon_raise")
		{
			return s_RaiseAbort;
		}
		if (verb == "weapon_aim")
		{
			return s_AimAbort;
		}
		if (verb == "weapon_fire")
		{
			return s_FireAbort;
		}
		if (verb == "weapon_sights")
		{
			return s_SightsAbort;
		}
		return "";
	}

	static void DisableRaiseOn(PlayerBase player)
	{
		HumanInputController hic;
		if (player)
		{
			hic = player.GetInputController();
			if (hic)
			{
				hic.OverrideRaise(HumanInputControllerOverrideType.DISABLED, false);
			}
		}
		s_RaiseArmed = false;
		s_RaisePlayer = null;
	}

	static void DisableAimOn(PlayerBase player)
	{
		HumanInputController hic;
		if (player)
		{
			hic = player.GetInputController();
			if (hic)
			{
				hic.OverrideAimChangeX(HumanInputControllerOverrideType.DISABLED, 0.0);
				hic.OverrideAimChangeY(HumanInputControllerOverrideType.DISABLED, 0.0);
			}
		}
		s_AimOutstanding = false;
		s_AimPlayer = null;
	}

	static void ReleaseAll(string why)
	{
		DisableRaiseOn(s_RaisePlayer);
		DisableAimOn(s_AimPlayer);
		s_FirePending = false;
		s_FirePlayer = null;
		s_FireDone = false;
		s_SightsWatch = false;
		s_SightsPlayer = null;
		s_AwaitTick = false;
		s_RaiseAbort = why;
		s_AimAbort = why;
		s_FireAbort = why;
		s_SightsAbort = why;
		s_RaiseGen = s_RaiseGen + 1;
		s_AimGen = s_AimGen + 1;
		s_FireGen = s_FireGen + 1;
		s_SightsGen = s_SightsGen + 1;
	}

	// Clears a one-tick watch when ITS job ends. A newer call has a newer
	// generation and must keep its own pending fire or sights watch.
	static void FinishWatch(string verb, int generation)
	{
		if (verb == "weapon_aim")
		{
			if (generation == s_AimGen)
			{
				DisableAimOn(s_AimPlayer);
			}
		}
		if (verb == "weapon_fire")
		{
			if (generation == s_FireGen)
			{
				s_FirePending = false;
				s_FirePlayer = null;
			}
		}
		if (verb == "weapon_sights")
		{
			if (generation == s_SightsGen)
			{
				s_SightsWatch = false;
				s_SightsPlayer = null;
			}
		}
	}

	static int BeginRaise(PlayerBase player, float ttlS)
	{
		float now;
		HumanInputController hic;
		s_RaiseAbort = "";
		s_RaiseGen = s_RaiseGen + 1;
		DisableRaiseOn(s_RaisePlayer);
		now = 0.0;
		if (GetGame())
		{
			now = GetGame().GetTickTime();
		}
		hic = player.GetInputController();
		if (hic)
		{
			hic.OverrideRaise(HumanInputControllerOverrideType.ENABLED, true);
		}
		s_RaisePlayer = player;
		s_RaiseDeadlineS = now + ttlS;
		s_RaiseArmed = true;
		s_AwaitTick = true;
		return s_RaiseGen;
	}

	static int BeginRelease(PlayerBase player)
	{
		float now;
		s_RaiseAbort = "";
		s_RaiseGen = s_RaiseGen + 1;
		DisableRaiseOn(s_RaisePlayer);
		DisableRaiseOn(player);
		now = 0.0;
		if (GetGame())
		{
			now = GetGame().GetTickTime();
		}
		s_RaiseDeadlineS = now;
		s_AwaitTick = true;
		return s_RaiseGen;
	}

	static int BeginAim(PlayerBase player, float dx, float dy)
	{
		HumanInputController hic;
		s_AimAbort = "";
		s_AimGen = s_AimGen + 1;
		DisableAimOn(s_AimPlayer);
		hic = player.GetInputController();
		if (hic)
		{
			hic.OverrideAimChangeX(HumanInputControllerOverrideType.ONE_FRAME, dx);
			hic.OverrideAimChangeY(HumanInputControllerOverrideType.ONE_FRAME, dy);
		}
		s_AimPlayer = player;
		s_AimOutstanding = true;
		s_AimSimAt = s_SimTick;
		s_AwaitTick = true;
		return s_AimGen;
	}

	static int BeginFire(PlayerBase player)
	{
		s_FireAbort = "";
		s_FireGen = s_FireGen + 1;
		s_FirePlayer = player;
		s_FirePending = true;
		s_FireDone = false;
		s_FireAccepted = false;
		s_FireReason = "";
		s_FireSimAt = s_SimTick;
		s_AwaitTick = true;
		return s_FireGen;
	}

	static int BeginSights(PlayerBase player)
	{
		s_SightsAbort = "";
		s_SightsGen = s_SightsGen + 1;
		s_SightsPlayer = player;
		s_SightsWatch = true;
		s_AwaitTick = true;
		return s_SightsGen;
	}

	static void OnCommandHandler(PlayerBase player)
	{
		PlayerBase live;
		if (!IsBusy())
		{
			return;
		}
		if (!player)
		{
			ReleaseAll("no_player");
			return;
		}
		if (!GetGame())
		{
			ReleaseAll("no_player");
			return;
		}
		// GetPlayer() returns DayZPlayer (game.c:946). Identity check needs PlayerBase.Cast.
		live = PlayerBase.Cast(GetGame().GetPlayer());
		if (player != live)
		{
			return;
		}
		if (!player.IsAlive())
		{
			ReleaseAll("player_dead");
			return;
		}
		if (s_RaiseArmed && s_RaisePlayer != player)
		{
			ReleaseAll("player_changed");
			return;
		}
		if (s_AimOutstanding && s_AimPlayer != player)
		{
			ReleaseAll("player_changed");
			return;
		}
		if (s_FirePending && s_FirePlayer != player)
		{
			ReleaseAll("player_changed");
			return;
		}
		if (s_SightsWatch && s_SightsPlayer != player)
		{
			ReleaseAll("player_changed");
			return;
		}
		s_SimTick = s_SimTick + 1;
		s_AwaitTick = false;
		if (s_FirePending)
		{
			if (s_SimTick > s_FireSimAt)
			{
				ConsumeFire(player);
			}
		}
		MaintainRaise(player);
		MaintainAim(player);
	}

	static void MaintainFromTick()
	{
		PlayerBase live;
		if (!IsBusy())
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
			ReleaseAll("no_player");
			return;
		}
		if (!live.IsAlive())
		{
			ReleaseAll("player_dead");
			return;
		}
		if (s_RaiseArmed && s_RaisePlayer != live)
		{
			ReleaseAll("player_changed");
			return;
		}
		if (s_AimOutstanding && s_AimPlayer != live)
		{
			ReleaseAll("player_changed");
			return;
		}
		if (s_FirePending && s_FirePlayer != live)
		{
			ReleaseAll("player_changed");
			return;
		}
		if (s_SightsWatch && s_SightsPlayer != live)
		{
			ReleaseAll("player_changed");
			return;
		}
		if (!s_RaiseArmed)
		{
			return;
		}
		if (GetGame().GetTickTime() > s_RaiseDeadlineS)
		{
			DisableRaiseOn(live);
		}
	}

	static void MaintainRaise(PlayerBase player)
	{
		HumanInputController hic;
		if (!s_RaiseArmed)
		{
			return;
		}
		if (!GetGame())
		{
			return;
		}
		if (GetGame().GetTickTime() > s_RaiseDeadlineS)
		{
			DisableRaiseOn(player);
			return;
		}
		hic = player.GetInputController();
		if (!hic)
		{
			return;
		}
		hic.OverrideRaise(HumanInputControllerOverrideType.ENABLED, true);
	}

	static void MaintainAim(PlayerBase player)
	{
		if (!s_AimOutstanding)
		{
			return;
		}
		if (s_SimTick > s_AimSimAt)
		{
			DisableAimOn(player);
		}
	}

	// WeaponManager.CanFire (weaponmanager.c:79) then Weapon_Base.CanFire
	// (weapon_base.c:1268). Both are bools, so the reason is the first
	// failing public clause. Empty, fired-out and jammed refuse here:
	// WeaponManager.Fire would still dry-fire those chambers.
	// "" when the shot may go. The client's ConsumeFire and the server's
	// copy of the request both call this one chain, each on its own values.
	static string FireRefusal(PlayerBase player)
	{
		Weapon_Base held;
		WeaponManager manager;
		DayZPlayerInventory inventory;
		int muzzle;

		if (!player)
		{
			return "no_player";
		}
		held = Weapon_Base.Cast(player.GetEntityInHands());
		if (!held)
		{
			return "no_weapon_in_hands";
		}
		if (player.IsLiftWeapon())
		{
			return "weapon_lifted";
		}
		if (!player.IsRaised())
		{
			return "not_raised";
		}
		if (held.IsDamageDestroyed())
		{
			return "weapon_destroyed";
		}
		inventory = player.GetDayZPlayerInventory();
		if (!inventory)
		{
			return "inventory_processing";
		}
		if (inventory.IsProcessing())
		{
			return "inventory_processing";
		}
		if (!player.IsWeaponRaiseCompleted())
		{
			return "raise_not_completed";
		}
		if (player.IsFighting())
		{
			return "fighting";
		}
		if (held.IsCoolDown())
		{
			return "cooldown";
		}
		muzzle = held.GetCurrentMuzzle();
		if (held.IsChamberEmpty(muzzle))
		{
			return "chamber_empty";
		}
		if (held.IsChamberFiredOut(muzzle))
		{
			return "chamber_fired_out";
		}
		if (held.IsJammed())
		{
			return "jammed";
		}
		if (!held.CanFire())
		{
			return "weapon_lifted";
		}
		manager = player.GetWeaponManager();
		if (!manager)
		{
			return "cannot_fire";
		}
		if (!manager.CanFire(held))
		{
			return "cannot_fire";
		}
		// CanFire (weaponmanager.c:79-87) skips these. Same predicates as
		// dispatch: IsAlive (object.c:523), IsUnconscious (playerbase.c:3655),
		// IsRestrained (playerbase.c:2040), IsInVehicle (dayzplayerimplement.c:465).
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
		return "";
	}

	static void ConsumeFire(PlayerBase player)
	{
		Weapon_Base held;
		WeaponManager manager;
		string refusal;

		s_FirePending = false;
		s_FireAccepted = false;
		s_FireReason = "";
		s_FireDone = true;
		refusal = FireRefusal(player);
		if (refusal != "")
		{
			s_FireReason = refusal;
			return;
		}
		held = Weapon_Base.Cast(player.GetEntityInHands());
		manager = player.GetWeaponManager();
		// The server copy goes first: when it cannot be sent, the client
		// does not fire either, so the two chambers do not disagree.
		refusal = SendFireRequest(held);
		if (refusal != "")
		{
			s_FireReason = refusal;
			return;
		}
		// The owner's prediction. Vanilla's HandleWeapons has no instance
		// gate and reads synced buttons (human.c:119-122), so the owner and
		// the server both call Fire there too.
		manager.Fire(held);
		s_FireAccepted = true;
	}

	// "" when the server has the request or needs none, else the refusal.
	// Multiplayer client only, as SendLiftWeaponSync (playerbase.c:8446):
	// offline, this one process is the server. CanStoreInputUserData is
	// false while the input channel is taken or full (gameplay.c:130).
	static string SendFireRequest(Weapon_Base held)
	{
		ScriptInputUserData request;
		if (!GetGame())
		{
			return "no_player";
		}
		if (!GetGame().IsMultiplayer())
		{
			return "";
		}
		if (!GetGame().IsClient())
		{
			return "";
		}
		if (KnownConnGen() == 0)
		{
			return "conn_gen_unknown";
		}
		if (!ScriptInputUserData.CanStoreInputUserData())
		{
			return "input_busy";
		}
		s_CloseRequestId = s_CloseRequestId + 1;
		request = new ScriptInputUserData();
		request.Write(MCP_INPUT_UDT_WEAPON_FIRE);
		request.Write(s_CloseRequestId);
		request.Write(KnownConnGen());
		request.Write(held);
		request.Send();
		return "";
	}

	// Same channel and gate as SendFireRequest. The caller sends before it
	// touches the client override, so a refusal changes neither side.
	static string SendRaiseRequest(bool raised, float ttlS)
	{
		ScriptInputUserData request;
		if (!GetGame())
		{
			return "no_player";
		}
		if (!GetGame().IsMultiplayer())
		{
			return "";
		}
		if (!GetGame().IsClient())
		{
			return "";
		}
		if (KnownConnGen() == 0)
		{
			return "conn_gen_unknown";
		}
		if (!ScriptInputUserData.CanStoreInputUserData())
		{
			return "input_busy";
		}
		s_CloseRequestId = s_CloseRequestId + 1;
		request = new ScriptInputUserData();
		request.Write(MCP_INPUT_UDT_WEAPON_RAISE);
		request.Write(s_CloseRequestId);
		request.Write(KnownConnGen());
		request.Write(raised);
		request.Write(ttlS);
		request.Send();
		return "";
	}
}

modded class PlayerBase
{
	// Server copy of the owner's weapon_fire and weapon_raise, per player.
	// OnInputUserDataProcess stores a request; this player's next
	// CommandHandler applies it, as vanilla does with the lift request
	// (playerbase.c:8415-8420, applied at :8496-8511). No ref on entities.
	protected bool m_MCPFireRequested;
	protected Weapon_Base m_MCPFireWeapon;
	protected bool m_MCPRaiseRequested;
	protected bool m_MCPRaiseRequestUp;
	protected float m_MCPRaiseRequestTtlS;
	protected bool m_MCPRaiseArmed;
	protected float m_MCPRaiseDeadlineS;
	protected Weapon_Base m_MCPRaiseWeapon;
	protected int m_MCPWeaponLastId;

	// playerbase.c:6250. Ours stop here: super's chain resets the melee
	// target for every type (dayzplayerimplement.c:2998-3001) and offers the
	// rest to the action manager (playerbase.c:6294-6295).
	override bool OnInputUserDataProcess(int userDataType, ParamsReadContext ctx)
	{
		if (userDataType == MCP_INPUT_UDT_WEAPON_FIRE)
		{
			MCPReadFireRequest(ctx);
			return true;
		}
		if (userDataType == MCP_INPUT_UDT_WEAPON_RAISE)
		{
			MCPReadRaiseRequest(ctx);
			return true;
		}
		return super.OnInputUserDataProcess(userDataType, ctx);
	}

	int MCPWeaponServerFloor()
	{
		return m_MCPWeaponLastId;
	}

	bool MCPWeaponPendingNow()
	{
		if (m_MCPFireRequested || m_MCPRaiseRequested || m_MCPRaiseArmed)
		{
			return true;
		}

		return false;
	}

	// Lease close (§2.7): same conn_gen rule as the move copy.
	bool MCPWeaponCloseServer(int floorId, int connGen)
	{
		if (connGen == 0 || connGen != MCPConnGenValue())
		{
			return false;
		}

		// Only requests at or below W are cleared: the stored request is the
		// last accepted one, so its id is m_MCPWeaponLastId before the raise.
		bool clearPending = m_MCPWeaponLastId <= floorId;
		if (floorId > m_MCPWeaponLastId)
		{
			m_MCPWeaponLastId = floorId;
		}

		if (clearPending && m_MCPFireRequested)
		{
			m_MCPFireRequested = false;
			m_MCPFireWeapon = null;
		}

		if (clearPending && m_MCPRaiseRequested)
		{
			m_MCPRaiseRequested = false;
		}

		if (clearPending && m_MCPRaiseArmed)
		{
			MCPServerReleaseRaise();
		}

		return true;
	}

	// A reconnecting client may be a new process whose raise/fire ids start
	// at 1 again, as m_MCPMoveLastId (MCP_PlayerMove.c OnReconnect). An old
	// in-flight request carries the previous conn_gen and is refused there.
	override void OnReconnect()
	{
		super.OnReconnect();
		m_MCPWeaponLastId = 0;
	}

	protected void MCPReadFireRequest(ParamsReadContext ctx)
	{
		Weapon_Base requested = null;
		int requestId = 0;
		int connGen = 0;
		if (!ctx.Read(requestId))
		{
			MCPFireVerdict(false, "read_failed");
			return;
		}

		if (!ctx.Read(connGen))
		{
			MCPFireVerdict(false, "read_failed");
			return;
		}

		if (connGen == 0 || connGen != MCPConnGenValue())
		{
			MCPFireVerdict(false, "conn_gen_mismatch");
			return;
		}

		if (!ctx.Read(requested))
		{
			MCPFireVerdict(false, "read_failed");
			return;
		}

		if (requestId <= m_MCPWeaponLastId)
		{
			MCPFireVerdict(false, "stale_weapon_id");
			return;
		}

		m_MCPWeaponLastId = requestId;
		if (m_MCPFireRequested)
		{
			MCPFireVerdict(false, "superseded");
		}
		m_MCPFireRequested = true;
		m_MCPFireWeapon = requested;
	}

	protected void MCPReadRaiseRequest(ParamsReadContext ctx)
	{
		bool raised = false;
		float ttlS = 0.0;
		int raiseId = 0;
		int connGen = 0;
		if (!ctx.Read(raiseId))
		{
			MCPRaiseVerdict(false, false, "read_failed");
			return;
		}

		if (!ctx.Read(connGen))
		{
			MCPRaiseVerdict(false, false, "read_failed");
			return;
		}

		if (connGen == 0 || connGen != MCPConnGenValue())
		{
			MCPRaiseVerdict(false, false, "conn_gen_mismatch");
			return;
		}

		if (!ctx.Read(raised))
		{
			MCPRaiseVerdict(false, false, "read_failed");
			return;
		}
		if (!ctx.Read(ttlS))
		{
			MCPRaiseVerdict(false, raised, "read_failed");
			return;
		}

		if (raiseId <= m_MCPWeaponLastId)
		{
			MCPRaiseVerdict(false, raised, "stale_weapon_id");
			return;
		}

		m_MCPWeaponLastId = raiseId;
		if (m_MCPRaiseRequested)
		{
			MCPRaiseVerdict(false, m_MCPRaiseRequestUp, "superseded");
		}
		m_MCPRaiseRequested = true;
		m_MCPRaiseRequestUp = raised;
		m_MCPRaiseRequestTtlS = ttlS;
	}

	// One script-log line per request: the server's own verdict.
	protected void MCPFireVerdict(bool accepted, string reason)
	{
		if (accepted)
		{
			Print("[DayZ_MCP] weapon_fire server accepted=1 reason=" + reason);
			return;
		}
		Print("[DayZ_MCP] weapon_fire server accepted=0 reason=" + reason);
	}

	// raised is the state the request asked for.
	protected void MCPRaiseVerdict(bool accepted, bool raised, string reason)
	{
		string line;
		line = "[DayZ_MCP] weapon_raise server accepted=0";
		if (accepted)
		{
			line = "[DayZ_MCP] weapon_raise server accepted=1";
		}
		if (raised)
		{
			line = line + " raised=1 reason=" + reason;
		}
		else
		{
			line = line + " raised=0 reason=" + reason;
		}
		Print(line);
	}

	// Runs every tick for every player; while nothing is pending or armed it
	// is three bool reads. Only the server instance acts on a request.
	protected void MCPServerWeaponRequests()
	{
		bool onServer;
		if (!m_MCPFireRequested)
		{
			if (!m_MCPRaiseRequested)
			{
				if (!m_MCPRaiseArmed)
				{
					return;
				}
			}
		}
		onServer = GetInstanceType() == DayZPlayerInstanceType.INSTANCETYPE_SERVER;
		MCPServerApplyRaise(onServer);
		MCPServerMaintainRaise();
		MCPServerApplyFire(onServer);
	}

	// A request replaces the previous one, as BeginRaise does on the client.
	protected void MCPServerApplyRaise(bool onServer)
	{
		bool raised;
		float ttlS;
		string refusal;
		HumanInputController hic;
		if (!m_MCPRaiseRequested)
		{
			return;
		}
		m_MCPRaiseRequested = false;
		raised = m_MCPRaiseRequestUp;
		ttlS = m_MCPRaiseRequestTtlS;
		MCPServerReleaseRaise();
		if (!onServer)
		{
			MCPRaiseVerdict(false, raised, "not_server");
			return;
		}
		if (!raised)
		{
			MCPRaiseVerdict(true, false, "");
			return;
		}
		refusal = MCPServerRaiseRefusal(ttlS);
		if (refusal != "")
		{
			MCPRaiseVerdict(false, true, refusal);
			return;
		}
		hic = GetInputController();
		hic.OverrideRaise(HumanInputControllerOverrideType.ENABLED, true);
		m_MCPRaiseArmed = true;
		m_MCPRaiseDeadlineS = GetGame().GetTickTime() + ttlS;
		m_MCPRaiseWeapon = Weapon_Base.Cast(GetEntityInHands());
		MCPRaiseVerdict(true, true, "");
	}

	// The client's bounds (DispatchWeaponRaise) and actor checks
	// (WeaponActorError), again on the server's copy. NaN fails every
	// comparison, so it is the one value that needs the self-test.
	protected string MCPServerRaiseRefusal(float ttlS)
	{
		Weapon_Base held;
		if (ttlS != ttlS)
		{
			return "bad_hold_ttl_s";
		}
		if (ttlS <= 0.0)
		{
			return "bad_hold_ttl_s";
		}
		if (ttlS > MCPWeaponControl.RAISE_MAX_TTL_S)
		{
			return "bad_hold_ttl_s";
		}
		if (!GetGame())
		{
			return "no_player";
		}
		if (!IsAlive())
		{
			return "player_dead";
		}
		if (IsUnconscious())
		{
			return "player_unconscious";
		}
		if (IsRestrained())
		{
			return "player_restrained";
		}
		if (IsInVehicle())
		{
			return "player_in_vehicle";
		}
		held = Weapon_Base.Cast(GetEntityInHands());
		if (!held)
		{
			return "no_weapon_in_hands";
		}
		if (!GetInputController())
		{
			return "no_input_controller";
		}
		return "";
	}

	// The server's own deadman, the same timer as the client's: expiry,
	// death, or the raised weapon leaving the hands drops the override.
	protected void MCPServerMaintainRaise()
	{
		Weapon_Base held;
		HumanInputController hic;
		if (!m_MCPRaiseArmed)
		{
			return;
		}
		if (!GetGame())
		{
			MCPServerReleaseRaise();
			return;
		}
		if (!IsAlive())
		{
			MCPServerReleaseRaise();
			Print("[DayZ_MCP] weapon_raise server released reason=player_dead");
			return;
		}
		held = Weapon_Base.Cast(GetEntityInHands());
		if (!held || held != m_MCPRaiseWeapon)
		{
			MCPServerReleaseRaise();
			Print("[DayZ_MCP] weapon_raise server released reason=weapon_left_hands");
			return;
		}
		if (GetGame().GetTickTime() > m_MCPRaiseDeadlineS)
		{
			MCPServerReleaseRaise();
			Print("[DayZ_MCP] weapon_raise server released reason=expired");
			return;
		}
		hic = GetInputController();
		if (hic)
		{
			hic.OverrideRaise(HumanInputControllerOverrideType.ENABLED, true);
		}
	}

	// Touches the input controller only when this code enabled the override.
	protected void MCPServerReleaseRaise()
	{
		HumanInputController hic;
		if (!m_MCPRaiseArmed)
		{
			return;
		}
		m_MCPRaiseArmed = false;
		m_MCPRaiseWeapon = null;
		hic = GetInputController();
		if (hic)
		{
			hic.OverrideRaise(HumanInputControllerOverrideType.DISABLED, false);
		}
	}

	// Inside CommandHandler, where ProcessWeaponEvent may run
	// (weapon_base.c:293). The client's own Fire does not reach this copy.
	protected void MCPServerApplyFire(bool onServer)
	{
		Weapon_Base requested;
		Weapon_Base held;
		string refusal;
		if (!m_MCPFireRequested)
		{
			return;
		}
		requested = m_MCPFireWeapon;
		m_MCPFireRequested = false;
		m_MCPFireWeapon = null;
		if (!onServer)
		{
			MCPFireVerdict(false, "not_server");
			return;
		}
		held = Weapon_Base.Cast(GetEntityInHands());
		if (!held)
		{
			MCPFireVerdict(false, "no_weapon_in_hands");
			return;
		}
		if (held != requested)
		{
			MCPFireVerdict(false, "weapon_mismatch");
			return;
		}
		refusal = MCPWeaponControl.FireRefusal(this);
		if (refusal != "")
		{
			MCPFireVerdict(false, refusal);
			return;
		}
		GetWeaponManager().Fire(held);
		MCPFireVerdict(true, "");
	}

	override void OnRPC(PlayerIdentity sender, int rpc_type, ParamsReadContext ctx)
	{
		super.OnRPC(sender, rpc_type, ctx);
		if (rpc_type != MCP_RPC_HANDS_TAKE)
		{
			if (rpc_type != MCP_RPC_HANDS_ATTACH)
			{
				return;
			}
		}
		// Dedicated server must not take: ActionTakeItemToHands bails there,
		// and PredictiveTakeEntityToHands needs the input-user-data channel.
		if (!GetGame())
		{
			return;
		}
		if (!GetGame().IsClient())
		{
			return;
		}
		if (GetGame().IsDedicatedServer())
		{
			return;
		}
		if (rpc_type == MCP_RPC_HANDS_ATTACH)
		{
			MCPApplyHandsAttachRpc(ctx);
			return;
		}
		MCPApplyHandsTakeRpc(ctx);
	}

	// validatedType is the classname the server checked. Serializer.Write(string)
	// is the same call notificationsystem.c uses. Returns false when the RPC
	// was not sent; the caller must not report accepted.
	bool MCPRequestTakeToHands(EntityAI item, string validatedType)
	{
		if (!item)
		{
			return false;
		}
		if (validatedType == "")
		{
			return false;
		}
		PlayerIdentity identity = GetIdentity();
		if (!identity)
		{
			return false;
		}
		int netLow = 0;
		int netHigh = 0;
		item.GetNetworkID(netLow, netHigh);
		ScriptRPC rpc = new ScriptRPC();
		if (!rpc.Write(netLow))
		{
			return false;
		}
		if (!rpc.Write(netHigh))
		{
			return false;
		}
		if (!rpc.Write(validatedType))
		{
			return false;
		}
		rpc.Send(this, MCP_RPC_HANDS_TAKE, true, identity);
		return true;
	}

	// Same predicates DispatchHandsTake used, so the client recheck cannot
	// drift from the server. Own cargo/attachment, an attachment of a world
	// entity that can detach, or ground, within UAMaxDistances.DEFAULT
	// (actionconstants.c:112).
	string MCPHandsTakeRefusal(ItemBase item)
	{
		if (!item)
		{
			return "not_an_item";
		}
		if (!item.IsTakeable())
		{
			return "not_takeable";
		}
		if (item.IsBeingPlaced())
		{
			return "not_takeable";
		}
		if (item.IsSetForDeletion())
		{
			return "not_takeable";
		}

		EntityAI held = GetEntityInHands();
		if (held == item)
		{
			return "already_in_hands";
		}

		string reachError = MCPHandsTakeReachError(item);
		if (reachError != "")
		{
			return reachError;
		}
		if (!item.CanPutIntoHands(this))
		{
			return "cannot_take";
		}
		if (held)
		{
			if (!GameInventory.CanSwapEntitiesEx(held, item))
			{
				return "hands_blocked";
			}
			return "";
		}

		GameInventory inventory = GetInventory();
		if (!inventory)
		{
			return "cannot_take";
		}
		if (!inventory.CanAddEntityIntoHands(item))
		{
			return "cannot_take";
		}
		return "";
	}

	protected string MCPHandsTakeReachError(ItemBase item)
	{
		int locType = InventoryLocationType.UNKNOWN;
		bool located = false;
		InventoryLocation loc = new InventoryLocation();
		GameInventory itemInventory = item.GetInventory();
		if (itemInventory)
		{
			located = itemInventory.GetCurrentInventoryLocation(loc);
		}
		if (located)
		{
			if (loc.IsValid())
			{
				locType = loc.GetType();
			}
		}

		if (locType == InventoryLocationType.HANDS)
		{
			if (loc.GetParent() == this)
			{
				return "already_in_hands";
			}
			return "not_reachable";
		}

		Man owner = item.GetHierarchyRootPlayer();
		if (owner == this)
		{
			if (locType == InventoryLocationType.CARGO)
			{
				return "";
			}
			if (locType == InventoryLocationType.PROXYCARGO)
			{
				return "";
			}
			if (locType == InventoryLocationType.ATTACHMENT)
			{
				return MCPHandsTakeAttachmentError(item);
			}
			return "not_reachable";
		}

		// Another player's item, worn or carried, is never taken.
		if (owner)
		{
			return "not_reachable";
		}

		// An attachment of any world entity, not only BaseBuildingBase: a
		// CarBattery in a BatteryCharger's slot (fb-20261011-215405-9608).
		// The detach predicates and the reach check below still apply.
		EntityAI parent = item.GetHierarchyParent();
		if (parent)
		{
			string detachError = MCPHandsTakeAttachmentError(item);
			if (detachError != "")
			{
				return detachError;
			}
		}

		if (locType == InventoryLocationType.TEMP)
		{
			return "not_reachable";
		}
		if (locType == InventoryLocationType.VEHICLE)
		{
			return "not_reachable";
		}
		if (locType == InventoryLocationType.CARGO)
		{
			return "not_reachable";
		}
		if (locType == InventoryLocationType.PROXYCARGO)
		{
			return "not_reachable";
		}
		if (!MCPHandsTakeWithinReach(item))
		{
			return "not_reachable";
		}
		return "";
	}

	protected string MCPHandsTakeAttachmentError(ItemBase item)
	{
		EntityAI parent = item.GetHierarchyParent();
		if (!parent)
		{
			return "not_reachable";
		}
		if (!item.CanDetachAttachment(parent))
		{
			return "not_reachable";
		}
		if (!parent.CanReleaseAttachment(item))
		{
			return "not_reachable";
		}
		return "";
	}

	protected bool MCPHandsTakeWithinReach(EntityAI item)
	{
		float reach = UAMaxDistances.DEFAULT;
		float reachSq = reach * reach;
		float distSq = vector.DistanceSq(GetPosition(), item.GetPosition());
		if (distSq > reachSq)
		{
			return false;
		}
		return true;
	}

	protected void MCPDropHandsTake(string reason)
	{
		Print("[DayZ_MCP] hands_take dropped reason=" + reason);
	}

	protected void MCPApplyHandsTakeRpc(ParamsReadContext ctx)
	{
		int netLow = 0;
		int netHigh = 0;
		string expectedType = "";
		if (!ctx.Read(netLow))
		{
			MCPDropHandsTake("read_failed");
			return;
		}
		if (!ctx.Read(netHigh))
		{
			MCPDropHandsTake("read_failed");
			return;
		}
		if (!ctx.Read(expectedType))
		{
			MCPDropHandsTake("read_failed");
			return;
		}
		if (netLow == 0)
		{
			if (netHigh == 0)
			{
				MCPDropHandsTake("not_networked");
				return;
			}
		}
		if (!ScriptInputUserData.CanStoreInputUserData())
		{
			MCPDropHandsTake("input_busy");
			return;
		}
		Object resolved = GetGame().GetObjectByNetworkId(netLow, netHigh);
		if (!resolved)
		{
			MCPDropHandsTake("not_streamed");
			return;
		}
		ItemBase item = ItemBase.Cast(resolved);
		if (!item)
		{
			MCPDropHandsTake("not_an_item");
			return;
		}
		// Compare the stored string. A GetType() == comparison is a known
		// validator warning, and a recycled network id of another class must
		// not pass. GetPersistentID (entityai.c:3375) is not sent: this tree
		// cannot show the client replica carries the same four ints for a
		// world_spawn that has not been saved, and a mismatch would refuse
		// every legitimate take.
		string seenType = item.GetType();
		if (expectedType == "")
		{
			MCPDropHandsTake("type_mismatch");
			return;
		}
		if (seenType != expectedType)
		{
			MCPDropHandsTake("type_mismatch");
			return;
		}
		string refusal = MCPHandsTakeRefusal(item);
		if (refusal != "")
		{
			MCPDropHandsTake(refusal);
			return;
		}
		PredictiveTakeEntityToHands(item);
	}

	// hands_attach (fb-20261011-215405-9608): the item in this player's hands
	// into one attachment slot of a world entity. Same predicates on the
	// server and in the owner's recheck, like MCPHandsTakeRefusal.
	string MCPHandsAttachRefusal(EntityAI target, int slotId)
	{
		if (!target)
		{
			return "not_entity_ai";
		}
		EntityAI item = GetEntityInHands();
		if (!item)
		{
			return "hands_empty";
		}
		if (target == item)
		{
			return "cannot_attach";
		}
		// A world entity only: nothing worn or carried by any player.
		if (target.GetHierarchyRootPlayer())
		{
			return "not_reachable";
		}
		if (target.IsSetForDeletion())
		{
			return "not_reachable";
		}
		GameInventory targetInventory = target.GetInventory();
		if (!targetInventory)
		{
			return "inventory_unavailable";
		}
		if (!InventorySlots.IsSlotIdValid(slotId))
		{
			return "slot_not_found";
		}
		if (!targetInventory.HasAttachmentSlot(slotId))
		{
			return "slot_not_found";
		}
		if (targetInventory.FindAttachment(slotId))
		{
			return "slot_occupied";
		}
		if (!MCPHandsTakeWithinReach(target))
		{
			return "not_reachable";
		}
		HumanInventory handsInventory = GetHumanInventory();
		if (!handsInventory)
		{
			return "hands_blocked";
		}
		if (!handsInventory.CanRemoveEntityInHands())
		{
			return "hands_blocked";
		}
		if (!item.CanPutAsAttachment(target))
		{
			return "cannot_attach";
		}
		if (!target.CanReceiveAttachment(item, slotId))
		{
			return "cannot_attach";
		}
		if (!targetInventory.CanAddAttachmentEx(item, slotId))
		{
			return "cannot_attach";
		}
		return "";
	}

	// Server side: ask the owner to run the predictive attach. The slot
	// travels by name; both types are the classnames the server checked.
	// Returns false when the RPC was not sent.
	bool MCPRequestAttachFromHands(EntityAI target, string targetType, EntityAI item, string itemType, string slotName)
	{
		if (!target)
		{
			return false;
		}
		if (!item)
		{
			return false;
		}
		if (targetType == "")
		{
			return false;
		}
		if (itemType == "")
		{
			return false;
		}
		PlayerIdentity identity = GetIdentity();
		if (!identity)
		{
			return false;
		}
		int targetLow = 0;
		int targetHigh = 0;
		target.GetNetworkID(targetLow, targetHigh);
		int itemLow = 0;
		int itemHigh = 0;
		item.GetNetworkID(itemLow, itemHigh);
		ScriptRPC rpc = new ScriptRPC();
		if (!rpc.Write(targetLow))
		{
			return false;
		}
		if (!rpc.Write(targetHigh))
		{
			return false;
		}
		if (!rpc.Write(targetType))
		{
			return false;
		}
		if (!rpc.Write(itemLow))
		{
			return false;
		}
		if (!rpc.Write(itemHigh))
		{
			return false;
		}
		if (!rpc.Write(itemType))
		{
			return false;
		}
		if (!rpc.Write(slotName))
		{
			return false;
		}
		rpc.Send(this, MCP_RPC_HANDS_ATTACH, true, identity);
		return true;
	}

	protected void MCPDropHandsAttach(string reason)
	{
		Print("[DayZ_MCP] hands_attach dropped reason=" + reason);
	}

	protected void MCPApplyHandsAttachRpc(ParamsReadContext ctx)
	{
		int targetLow = 0;
		int targetHigh = 0;
		string targetType = "";
		int itemLow = 0;
		int itemHigh = 0;
		string itemType = "";
		string slotName = "";
		if (!ctx.Read(targetLow))
		{
			MCPDropHandsAttach("read_failed");
			return;
		}
		if (!ctx.Read(targetHigh))
		{
			MCPDropHandsAttach("read_failed");
			return;
		}
		if (!ctx.Read(targetType))
		{
			MCPDropHandsAttach("read_failed");
			return;
		}
		if (!ctx.Read(itemLow))
		{
			MCPDropHandsAttach("read_failed");
			return;
		}
		if (!ctx.Read(itemHigh))
		{
			MCPDropHandsAttach("read_failed");
			return;
		}
		if (!ctx.Read(itemType))
		{
			MCPDropHandsAttach("read_failed");
			return;
		}
		if (!ctx.Read(slotName))
		{
			MCPDropHandsAttach("read_failed");
			return;
		}
		if (!ScriptInputUserData.CanStoreInputUserData())
		{
			MCPDropHandsAttach("input_busy");
			return;
		}
		EntityAI target = EntityAI.Cast(GetGame().GetObjectByNetworkId(targetLow, targetHigh));
		if (!target)
		{
			MCPDropHandsAttach("not_streamed");
			return;
		}
		// Compare stored strings, as MCPApplyHandsTakeRpc does: a recycled
		// network id of another class must not pass.
		string seenTargetType = target.GetType();
		if (targetType == "")
		{
			MCPDropHandsAttach("type_mismatch");
			return;
		}
		if (seenTargetType != targetType)
		{
			MCPDropHandsAttach("type_mismatch");
			return;
		}
		EntityAI held = GetEntityInHands();
		if (!held)
		{
			MCPDropHandsAttach("hands_empty");
			return;
		}
		int heldLow = 0;
		int heldHigh = 0;
		held.GetNetworkID(heldLow, heldHigh);
		if (heldLow != itemLow)
		{
			MCPDropHandsAttach("hands_changed");
			return;
		}
		if (heldHigh != itemHigh)
		{
			MCPDropHandsAttach("hands_changed");
			return;
		}
		string seenItemType = held.GetType();
		if (seenItemType != itemType)
		{
			MCPDropHandsAttach("hands_changed");
			return;
		}
		int slotId = InventorySlots.GetSlotIdFromString(slotName);
		string refusal = MCPHandsAttachRefusal(target, slotId);
		if (refusal != "")
		{
			MCPDropHandsAttach(refusal);
			return;
		}
		PredictiveTakeEntityToTargetAttachmentEx(target, held, slotId);
	}

	// super runs HandleWeapons first; the shot is after that. The server
	// applies the owner's requests before the returns below, which it never
	// passes (the statics stay idle there and GetPlayer() is null). The rest
	// is the local player only, while an override or a one-tick read is out.
	override void CommandHandler(float pDt, int pCurrentCommandID, bool pCurrentCommandFinished)
	{
		PlayerBase live;
		super.CommandHandler(pDt, pCurrentCommandID, pCurrentCommandFinished);
		MCPServerWeaponRequests();
		// player_look_at pulses on this tick even when no weapon override is active.
		if (GetGame())
		{
			live = PlayerBase.Cast(GetGame().GetPlayer());
			if (this == live)
			{
				MCPWeaponControl.CountHandlerTick();
				MCPLookAtControl.OnCommandHandler(live, pDt);
			}
		}
		if (!MCPWeaponControl.IsBusy())
		{
			return;
		}
		if (!GetGame())
		{
			return;
		}
		// GetPlayer() returns DayZPlayer (game.c:946). Identity check needs PlayerBase.Cast.
		live = PlayerBase.Cast(GetGame().GetPlayer());
		if (this != live)
		{
			return;
		}
		MCPWeaponControl.OnCommandHandler(this);
	}
}
