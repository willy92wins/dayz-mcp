//! DayZ_MCP: the UAInput actions dayz-mcp holds at a value on this side, so a
//! mod can ask instead of reading the key. An override made with
//! UAInterface.SyncedOverride never reaches the mod's own reads (SyncedValue
//! and UAInput.Local* stay 0). A mod needs only MCPHeldInput.Get(player,
//! action, value); Hold and Clear belong to MCPInputOverrideControl and nothing
//! else calls them. A mod guards its call with #ifdef DAYZ_MCP_HELD_INPUT
//! (defines[] in config.cpp), so it compiles unchanged without this addon.
class MCPHeldInput
{
	protected static Man s_Player;
	protected static ref map<string, float> s_Values;

	//! True while dayz-mcp holds this action for this player on this side; value is then the held value.
	static bool Get(Man player, string action, out float value)
	{
		if (!player || !s_Player || player != s_Player || !s_Values)
		{
			return false;
		}
		if (!s_Values.Contains(action))
		{
			return false;
		}
		value = s_Values.Get(action);
		return true;
	}

	// Replaces the whole table once every action of the map is applied.
	static void Hold(Man player, array<string> names, array<float> values)
	{
		int i;
		s_Player = player;
		s_Values = new map<string, float>();
		i = 0;
		while (i < names.Count())
		{
			s_Values.Set(names.Get(i), values.Get(i));
			i = i + 1;
		}
	}

	// Empties the table when the held map is released.
	static void Clear()
	{
		s_Player = null;
		s_Values = null;
	}
};
