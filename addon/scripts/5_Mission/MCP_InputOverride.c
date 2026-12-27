//! input_override (fb-20261225-120009-4a2a, fb-20261130-144941-5f39): the
//! UAInput actions this bridge holds at given values. On the client the
//! engine's own view actions obey the override: UAAimLeft, UAAimRight,
//! UAAimUp and UAAimDown turn the first-person view, on foot and seated,
//! about 182 degrees per second per 1.0 and up to the seat's view limit;
//! UAMoveForward and UAGetOver do not obey. A mod sees nothing of it: its
//! SyncedValue, SyncedPress, SyncedHold, SyncedClick, SyncedRelease,
//! SyncedDbl and UAInput.Local* readers stay 0 on the client and on the
//! server, so it asks MCPHeldInput.Get (MCP_HeldInput.c), whose table Apply
//! fills and ReleaseAll clears. On the dedicated server SyncedOverride
//! answers false: there Apply is called with engine false, only the table
//! is filled and no engine call is made. An override lives in the interface
//! of the player it was applied to and is removed by name. ApplyOne and
//! RemoveOne are the only callers of the engine override calls
//! (UAInterface.SyncedOverride and SyncedRemoveOverride,
//! 3_game/inputapi/uainput.c under INPUT_OVERRIDE); every use of them is
//! inside #ifdef INPUT_OVERRIDE, because only DayZDiag 1.30 compiles that
//! block. OverrideInputType.HOLD is what the game's own bots pass for analog
//! and button actions (4_world/systems/bot/bot_attack.c:21,45,101). Nothing
//! stays held without a scheduled release: the phase (click, hold), the
//! press TTL, restore, death or a change of the local player, shutdown and
//! the lease close census, all of them through ReleaseAll. s_Engine records
//! whether the held map is also in the engine (client) or only in the table
//! (server), and ReleaseAll undoes what Apply did. Maintained from
//! MCPClientBridge.OnTick (local player) and MCPBridge.OnTick (the holder
//! while it has an identity) on the MCPInputTriggerControl pattern.
class MCPInputOverrideControl
{
	// Counts MaintainFromTick calls, one per bridge OnTick.
	static int s_Tick;
	static bool s_Held;
	// True while the held map is also in the engine (client); false when
	// only MCPHeldInput holds it (server).
	static bool s_Engine;
	static string s_Edge;
	static int s_PressTick;
	static float s_DueS;
	static PlayerBase s_Player;
	static int s_Gen;
	static ref array<string> s_Names;
	static ref array<float> s_Values;
	static ref array<int> s_Ids;
	// MCPWeaponControl.HandlerTick when the held map was applied.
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

	// The player the held map belongs to, or null when nothing is held. The
	// server bridge passes it to MaintainFromTick while it still has an
	// identity, so the tick of one bridge does not release the other's hold.
	static PlayerBase HeldPlayer()
	{
		if (!s_Held)
		{
			return null;
		}
		return s_Player;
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
		if (!s_Held || !s_Names)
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

	// Removes every held name from the interface of player. ReleaseAll calls
	// it when the map was also in the engine; Apply calls it when the engine
	// map is replaced by one held only in MCPHeldInput.
	static void RemoveAll(PlayerBase player)
	{
		int i;
		if (!s_Names)
		{
			return;
		}
		i = 0;
		while (i < s_Names.Count())
		{
			RemoveOne(player, s_Names.Get(i));
			i = i + 1;
		}
	}

	// Applies the whole map or nothing. Every name was resolved by the
	// caller. engine true also puts each action in the engine
	// (SyncedOverride), which is the client; engine false only fills
	// MCPHeldInput, which is the server. A held override belongs to another
	// player: it is released first. A map that was in the engine is removed
	// from it when the new map is not. A name already held takes its new
	// value in place; a name the new map drops is removed once every new
	// value went in. When the engine refuses one, what this call changed is
	// rolled back (a new action is removed, an action the engine already
	// had gets its old value back), an earlier press stays as it was, and
	// the refused action's name is returned. "" means the map is held and
	// s_Gen is its new generation.
	static string Apply(PlayerBase player, string edge, float dueS, array<string> names, array<float> values, array<int> ids, bool engine)
	{
		string refused;
		string name;
		int i;
		int j;
		bool restoreEngine;
		array<string> appliedNames;
		refused = "";
		appliedNames = new array<string>();
		restoreEngine = false;
		if (s_Held && s_Player == player && s_Engine)
		{
			restoreEngine = true;
		}
		if (s_Held && s_Player != player)
		{
			ReleaseAll("player_changed");
		}
		if (s_Held && s_Engine && !engine)
		{
			RemoveAll(player);
			restoreEngine = false;
		}
		if (engine)
		{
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
					if (j < 0 || !restoreEngine)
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
			if (s_Held && s_Engine)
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
		}
		s_Gen = s_Gen + 1;
		s_Held = true;
		s_Engine = engine;
		s_Player = player;
		s_Edge = edge;
		s_DueS = dueS;
		s_PressTick = s_Tick;
		s_PressHandlerTick = MCPWeaponControl.HandlerTick();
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
		MCPHeldInput.Hold(player, s_Names, s_Values);
		s_Readings = new array<ref MCPInputOverrideReading>();
		s_ReadingsGen = 0;
		s_ReadingsWindow = false;
		return "";
	}

	// One reading per held action, taken while the override is still applied:
	// the action as it was asked for and whether the game window was active.
	static void TakeReadings()
	{
		MCPInputOverrideReading reading;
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
		i = 0;
		while (i < s_Names.Count())
		{
			reading = new MCPInputOverrideReading();
			reading.name = s_Names.Get(i);
			reading.input_id = s_Ids.Get(i);
			reading.value = s_Values.Get(i);
			s_Readings.Insert(reading);
			i = i + 1;
		}
	}

	// Removes every held action from the interface of the player that holds
	// it, when that player object still exists and the map was also in the
	// engine, and records why. The held state is cleared first, so a handler
	// that reaches here again finds nothing to release.
	static void ReleaseAll(string why)
	{
		PlayerBase owner;
		bool engine;
		if (!s_Held)
		{
			return;
		}
		owner = s_Player;
		engine = s_Engine;
		s_Held = false;
		s_Engine = false;
		s_Player = null;
		s_ReleasedGen = s_Gen;
		s_ReleasedBy = why;
		s_ReleaseTick = s_Tick;
		MCPHeldInput.Clear();
		if (engine && owner)
		{
			RemoveAll(owner);
		}
	}

	// Once per bridge OnTick, before the job runner, so a hold or a click
	// answers in the tick of its release. live is the player the caller
	// says must still hold it: the local player on the client, the holder
	// while it has an identity on the server, null when it has none.
	// Returns before any engine call while no action is held. A null,
	// changed or dead player releases at once, from the interface of the
	// player the override was applied to. A press takes its readings on the
	// first tick after it was applied and stays held until its TTL; a hold
	// and a click take theirs on the tick that releases them, before
	// anything is removed.
	static void MaintainFromTick(PlayerBase live)
	{
		s_Tick = s_Tick + 1;
		if (!s_Held)
		{
			return;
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
			if (MCPWeaponControl.HandlerTick() <= s_PressHandlerTick)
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
