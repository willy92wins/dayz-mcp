//! input_override (fb-20261225-120009-4a2a, fb-20261130-144941-5f39): the
//! UAInput actions this bridge holds at given values, so a mod's inputs.xml
//! action reads them through player.GetInputInterface().SyncedValue(name).
//! An override lives in the interface of the player it was applied to and is
//! removed by name. ApplyOne and RemoveOne are the only callers of the
//! engine override calls (UAInterface.SyncedOverride and
//! SyncedRemoveOverride, 3_game/inputapi/uainput.c under INPUT_OVERRIDE) and
//! TakeReadings the only caller of the readers (UAInterface.SyncedValue,
//! UAInput.LocalValue); every use of them is inside #ifdef INPUT_OVERRIDE,
//! because only DayZDiag 1.30 compiles that block. OverrideInputType.HOLD is
//! what the game's own bots pass for analog and button actions
//! (4_world/systems/bot/bot_attack.c:21,45,101). NOT measured: whether an
//! override reaches UAInput.LocalValue, whether it passes SyncedValue's focus
//! check, and which override type SyncedPress or SyncedClick read. Nothing
//! stays held without a scheduled release: the phase (click, hold), the
//! press TTL, restore, death or a change of the local player, shutdown and
//! the lease close census, all of them through ReleaseAll. Maintained from
//! MCPClientBridge.OnTick on the MCPInputTriggerControl pattern.
class MCPInputOverrideControl
{
	// Counts MaintainFromTick calls, one per bridge OnTick.
	static int s_Tick;
	static bool s_Held;
	static string s_Edge;
	static int s_PressTick;
	static float s_DueS;
	static PlayerBase s_Player;
	static int s_Gen;
	static ref array<string> s_Names;
	static ref array<float> s_Values;
	static ref array<int> s_Ids;
	// CommandHandler ticks of the local player, counted while a click is held.
	static int s_HandlerTick;
	static int s_PressHandlerTick;
	// The last release, read by the job that waits on it and by not_held.
	static int s_ReleasedGen;
	static string s_ReleasedBy;
	static int s_ReleaseTick;
	// The readings taken for one generation, while the override was held.
	static int s_ReadingsGen;
	static bool s_ReadingsWindow;
	static ref array<ref MCPInputOverrideReading> s_Readings;

	// False on a build without INPUT_OVERRIDE: the retail client and
	// DayZServer_x64.exe do not contain the override calls.
	static bool Available()
	{
		bool available;
		available = false;
#ifdef INPUT_OVERRIDE
		available = true;
#endif
		return available;
	}

	static bool IsHeld()
	{
		return s_Held;
	}

	static string HeldEdge()
	{
		if (!s_Held)
		{
			return "";
		}
		return s_Edge;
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

	static bool HasLastRelease()
	{
		return s_ReleasedGen > 0;
	}

	static string ReleasedBy()
	{
		return s_ReleasedBy;
	}

	static int ReleaseTick()
	{
		return s_ReleaseTick;
	}

	static bool ReadingsFor(int generation)
	{
		if (s_ReadingsGen != generation)
		{
			return false;
		}
		return s_Readings != null;
	}

	static bool WindowActive()
	{
		return s_ReadingsWindow;
	}

	static int ReadingsCount()
	{
		if (!s_Readings)
		{
			return 0;
		}
		return s_Readings.Count();
	}

	static MCPInputOverrideReading ReadingAt(int index)
	{
		if (!s_Readings)
		{
			return null;
		}
		if (index < 0 || index >= s_Readings.Count())
		{
			return null;
		}
		return s_Readings.Get(index);
	}

	// Index of an action in the held map, -1 when the map does not hold it.
	static int HeldIndex(string name)
	{
		if (!s_Names)
		{
			return -1;
		}
		return s_Names.Find(name);
	}

	// Holds one action at a value. The one caller of SyncedOverride: HOLD is
	// the type the game's own bots pass, oneTime false. A false answer is
	// the engine refusing the action.
	static bool ApplyOne(PlayerBase player, string name, float value)
	{
#ifdef INPUT_OVERRIDE
		UAInterface iface;
		iface = null;
		if (player)
		{
			iface = player.GetInputInterface();
		}
		if (iface)
		{
			return iface.SyncedOverride(name, value, OverrideInputType.HOLD, false);
		}
#endif
		return false;
	}

	// Removes one action from the interface of the player that holds it.
	// The one caller of SyncedRemoveOverride.
	static void RemoveOne(PlayerBase player, string name)
	{
#ifdef INPUT_OVERRIDE
		UAInterface iface;
		iface = null;
		if (player)
		{
			iface = player.GetInputInterface();
		}
		if (iface)
		{
			iface.SyncedRemoveOverride(name);
		}
#endif
	}

	// Applies the whole map or nothing. Every name was resolved by the
	// caller. A name already held takes its new value in place; a name the
	// new map drops is removed once every new value went in. When the engine
	// refuses one, what this call changed is rolled back (a new action is
	// removed, an action already held gets its old value back), an earlier
	// press stays as it was, and the refused action's name is returned. ""
	// means the map is held and s_Gen is its new generation.
	static string Apply(PlayerBase player, string edge, float dueS, array<string> names, array<float> values, array<int> ids)
	{
		string refused;
		string name;
		int i;
		int j;
		array<string> appliedNames;
		refused = "";
		appliedNames = new array<string>();
		i = 0;
		while (i < names.Count())
		{
			name = names.Get(i);
			if (!ApplyOne(player, name, values.Get(i)))
			{
				refused = name;
				break;
			}
			appliedNames.Insert(name);
			i = i + 1;
		}
		if (refused != "")
		{
			i = 0;
			while (i < appliedNames.Count())
			{
				name = appliedNames.Get(i);
				j = HeldIndex(name);
				if (j < 0)
				{
					RemoveOne(player, name);
				}
				else
				{
					ApplyOne(player, name, s_Values.Get(j));
				}
				i = i + 1;
			}
			return refused;
		}
		if (s_Held)
		{
			i = 0;
			while (i < s_Names.Count())
			{
				name = s_Names.Get(i);
				if (names.Find(name) < 0)
				{
					RemoveOne(player, name);
				}
				i = i + 1;
			}
		}
		s_Gen = s_Gen + 1;
		s_Held = true;
		s_Player = player;
		s_Edge = edge;
		s_DueS = dueS;
		s_PressTick = s_Tick;
		s_PressHandlerTick = s_HandlerTick;
		s_Names = new array<string>();
		s_Values = new array<float>();
		s_Ids = new array<int>();
		i = 0;
		while (i < names.Count())
		{
			s_Names.Insert(names.Get(i));
			s_Values.Insert(values.Get(i));
			s_Ids.Insert(ids.Get(i));
			i = i + 1;
		}
		s_Readings = new array<ref MCPInputOverrideReading>();
		s_ReadingsGen = 0;
		s_ReadingsWindow = false;
		return "";
	}

	// One reading per held action, taken while the override is still applied:
	// what the UAInput readers answer for each action and whether the game
	// window was active. Whether an override moves any reader is not measured.
	static void TakeReadings()
	{
#ifdef INPUT_OVERRIDE
		MCPInputOverrideReading reading;
		UAInterface iface;
		UAInputAPI api;
		UAInput input;
		int i;
		if (!s_Held)
		{
			return;
		}
		s_Readings = new array<ref MCPInputOverrideReading>();
		s_ReadingsGen = s_Gen;
		s_ReadingsWindow = false;
		if (GetGame())
		{
			s_ReadingsWindow = GetGame().IsAppActive();
		}
		iface = null;
		if (s_Player)
		{
			iface = s_Player.GetInputInterface();
		}
		api = GetUApi();
		i = 0;
		while (i < s_Names.Count())
		{
			reading = new MCPInputOverrideReading();
			reading.name = s_Names.Get(i);
			reading.input_id = s_Ids.Get(i);
			reading.value = s_Values.Get(i);
			if (iface)
			{
				reading.synced = iface.SyncedValue(reading.name, true);
				reading.synced_any_focus = iface.SyncedValue(reading.name, false);
			}
			input = null;
			if (api)
			{
				input = api.GetInputByName(reading.name);
			}
			if (input)
			{
				reading.local_value = input.LocalValue();
			}
			s_Readings.Insert(reading);
			i = i + 1;
		}
#endif
	}

	// Removes every held action from the interface of the player that holds
	// it, when that player object still exists, and records why. The held
	// state is cleared first, so a handler that reaches here again finds
	// nothing to release.
	static void ReleaseAll(string why)
	{
		PlayerBase owner;
		int i;
		if (!s_Held)
		{
			return;
		}
		owner = s_Player;
		s_Held = false;
		s_Player = null;
		s_ReleasedGen = s_Gen;
		s_ReleasedBy = why;
		s_ReleaseTick = s_Tick;
		if (owner)
		{
			i = 0;
			while (i < s_Names.Count())
			{
				RemoveOne(owner, s_Names.Get(i));
				i = i + 1;
			}
		}
	}

	// From the local player's CommandHandler (the modded PlayerBase at the end
	// of this file). Counts only while a click is held, so a click stays held
	// until the CommandHandler has run a full tick after the one of the press.
	// MCPWeaponControl.SimTick counts CommandHandler ticks only while that
	// control is busy (MCP_Weapon.c:1741-1755), so it cannot time a click made
	// with no weapon action in flight.
	static void OnCommandHandler(PlayerBase player)
	{
		PlayerBase live;
		if (!s_Held)
		{
			return;
		}
		if (s_Edge != "click")
		{
			return;
		}
		if (!GetGame())
		{
			return;
		}
		live = PlayerBase.Cast(GetGame().GetPlayer());
		if (player != live)
		{
			return;
		}
		if (player != s_Player)
		{
			return;
		}
		s_HandlerTick = s_HandlerTick + 1;
	}

	// Once per bridge OnTick, before the job runner, so a hold or a click
	// answers in the tick of its release. Returns before any engine call
	// while no action is held. A missing, changed or dead local player
	// releases at once, from the interface of the player the override was
	// applied to. A press takes its readings on the first tick after it was
	// applied and stays held until its TTL; a hold and a click take theirs
	// on the tick that releases them, before anything is removed.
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
			if (s_HandlerTick <= s_PressHandlerTick)
			{
				return;
			}
			TakeReadings();
			ReleaseAll("phase");
			return;
		}
		if (s_Edge == "press" && s_ReadingsGen != s_Gen)
		{
			TakeReadings();
		}
		if (GetGame().GetTickTime() < s_DueS)
		{
			return;
		}
		if (s_Edge == "hold")
		{
			TakeReadings();
			ReleaseAll("phase");
			return;
		}
		ReleaseAll("ttl");
	}
};

// The CommandHandler of the local player, for the click phase only: see
// MCPInputOverrideControl.OnCommandHandler. Other files mod PlayerBase the
// same way (4_World/MCP_Weapon.c:1727) and call super first.
modded class PlayerBase
{
	override void CommandHandler(float pDt, int pCurrentCommandID, bool pCurrentCommandFinished)
	{
		super.CommandHandler(pDt, pCurrentCommandID, pCurrentCommandFinished);
		if (MCPInputOverrideControl.IsHeld() && MCPInputOverrideControl.HeldEdge() == "click")
		{
			MCPInputOverrideControl.OnCommandHandler(this);
		}
	}
};
