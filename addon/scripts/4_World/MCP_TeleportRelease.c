// player_teleport (fb-20261227-154228-0e14): a player who stood on the deck of a
// vehicle with the engine running and is moved by player_teleport stays linked
// to the vehicle in their own client, and the character falls through the
// terrain until it connects again. Measured on 2026-12-27, DayZ 1.30.164484 and
// one mod aircraft: 4 of 6 teleports with the engine running, 0 of 1 with it
// stopped. What let go of the vehicle, 2 of 2, was LinkToLocalSpaceOf with the
// player's transform in the space of the vehicle in one frame and
// UnlinkFromLocalSpace in the next; UnlinkFromLocalSpace alone and
// StartCommand_Move did not. Measured on 2026-12-28: a player already falling
// while linked (~44 m/s) let go with that pair (2 of 2) but kept the fall speed
// and did not stand up (0 of 2); SetVelocity(body, vector.Zero) right after
// UnlinkFromLocalSpace left it standing 0.2 and 0.4 s later (2 of 2), where
// StartCommand_Fall(0.1) and StartCommand_Fall(0) did not (0 of 1 each). On the
// deck of a mod Osprey on the ground (engine running) player_teleport left the
// player standing 7 of 7 in under 0.5 s, where a plain SetPosition left it
// falling, 4 of 6. On a Boat_01_Orange in water (engine stopped) 2 of 3 jumps
// stood; in the third the PC stalled 0.6 s and, until the client released, the
// server carried the player with the boat 1 m under the terrain before the
// client received anything, which the client addon cannot avoid.
//
// DispatchPlayerTeleport (MCPBridge.c) sends MCP_RPC_TELEPORTED to the owner of
// the body on every teleport that moves a player on foot; that client arms
// MCPTeleportReleaseControl, which releases the deck and brakes the fall.
const int MCP_RPC_TELEPORTED = 78541075;

//! Owner-side watch of a player_teleport on foot (DispatchPlayerTeleport,
//! MCPBridge.c). The message carries the destination. Arrived is under
//! ARRIVE_RADIUS_M horizontally from the destination. Held is arrived, alive,
//! no parent, no vehicle command, a linked entity and a floor entity that is
//! not that linked entity (standing on the deck, floor and linked are the same
//! entity). A held character is released with the measured pair and brake:
//! LinkTo in one tick, then UnlinkFromLocalSpace and SetVelocity(body,
//! vector.Zero) in the next, and the unlink always runs, on the body that was
//! linked. Still held RETRY_S after a release, it is released again. The watch
//! ends after SETTLED_S arrived with a floor and not held, or WATCH_S after the
//! message. Maintained from MCPClientBridge.OnTick, before
//! the job runner; with nothing armed it returns before any engine call.
//! MCPClientBridge.Shutdown calls Shutdown: the pending unlink has no next
//! tick there, and these 4_World statics outlive the mission.
//!
//! Only dayz-mcp's own teleport is released: the message comes from
//! DispatchPlayerTeleport and from nothing else. A teleport made by a mod or an
//! admin tool keeps the behaviour of the game, fall included: dayz-mcp is there
//! to test mods and must not hide that fall from the person testing one.
class MCPTeleportReleaseControl
{
	static const float TICK_MAX_S = 0.1;
	static const float ARRIVE_RADIUS_M = 5.0;
	static const float RETRY_S = 0.25;
	static const float SETTLED_S = 1.0;
	static const float WATCH_S = 5.0;

	static bool s_Armed;
	// A LinkTo was done and its unlink is due on the next tick. Kept apart
	// from s_Armed: the unlink runs even when the watch ended, the body died
	// or a new message came in between.
	static bool s_PendingUnlink;
	// The body that was linked. No ref to an entity is kept.
	static PlayerBase s_Body;
	static int s_Attempt;
	static float s_ElapsedS;
	static float s_SinceReleaseS;
	static float s_SettledS;
	static vector s_Target;

	// The message arrived at the owner of this body. A new destination starts
	// the watch again; an unlink still pending stays pending.
	static void Begin(vector destination)
	{
		s_Target = destination;
		s_Armed = true;
		s_Attempt = 0;
		s_ElapsedS = 0.0;
		s_SettledS = 0.0;
		// So the first held tick releases at once, without a wait.
		s_SinceReleaseS = RETRY_S;
	}

	static bool Arrived(PlayerBase body)
	{
		float dx;
		float dz;
		vector pos;
		if (!body)
		{
			return false;
		}
		pos = body.GetPosition();
		dx = pos[0] - s_Target[0];
		dz = pos[2] - s_Target[2];
		if (dx * dx + dz * dz < ARRIVE_RADIUS_M * ARRIVE_RADIUS_M)
		{
			return true;
		}
		return false;
	}

	static bool Held(PlayerBase body, bool arrived, IEntity linked, IEntity floorEntity)
	{
		if (!arrived)
		{
			return false;
		}
		if (!body.IsAlive())
		{
			return false;
		}
		if (body.GetParent())
		{
			return false;
		}
		if (body.GetCommand_Vehicle())
		{
			return false;
		}
		if (!linked)
		{
			return false;
		}
		if (floorEntity == linked)
		{
			return false;
		}
		return true;
	}

	// The first call of the measured pair (2 of 2 in game, 2026-12-27). The
	// second one, UnlinkFromLocalSpace, is MaintainFromTick's next tick, with
	// the brake of a fall that was already going.
	static void LinkTo(PlayerBase body, IEntity vehicle)
	{
		vector hull[4];
		vector bodyMat[4];
		vector place[4];
		vehicle.GetTransform(hull);
		body.GetTransform(bodyMat);
		Math3D.MatrixInvMultiply4(hull, bodyMat, place);
		body.LinkToLocalSpaceOf(vehicle, place);
	}

	static void MaintainFromTick(float timeslice)
	{
		float dt;
		PlayerBase live;
		PlayerBase body;
		IEntity linked;
		IEntity floorEntity;
		bool arrived;
		bool held;
		if (!s_Armed && !s_PendingUnlink)
		{
			return;
		}
		// A frame that loaded the new place can last seconds; it must not use
		// the watch up.
		dt = timeslice;
		if (dt > TICK_MAX_S)
		{
			dt = TICK_MAX_S;
		}
		s_ElapsedS = s_ElapsedS + dt;
		s_SinceReleaseS = s_SinceReleaseS + dt;
		if (s_PendingUnlink)
		{
			s_PendingUnlink = false;
			body = s_Body;
			s_Body = null;
			if (body)
			{
				body.UnlinkFromLocalSpace();
				SetVelocity(body, vector.Zero);
			}
			s_SinceReleaseS = 0.0;
		}
		if (!s_Armed)
		{
			return;
		}
		live = null;
		if (GetGame())
		{
			live = PlayerBase.Cast(GetGame().GetPlayer());
		}
		linked = null;
		floorEntity = null;
		if (live)
		{
			linked = live.PhysicsGetLinkedEntity();
			floorEntity = live.PhysicsGetFloorEntity();
		}
		arrived = Arrived(live);
		held = Held(live, arrived, linked, floorEntity);
		if (arrived && floorEntity && !held)
		{
			s_SettledS = s_SettledS + dt;
		}
		else
		{
			s_SettledS = 0.0;
		}
		if (s_SettledS >= SETTLED_S)
		{
			s_Armed = false;
			return;
		}
		if (s_ElapsedS >= WATCH_S)
		{
			s_Armed = false;
			if (held)
			{
				Print("[DayZ_MCP] player_teleport release watch ended held vehicle=" + linked.ClassName() + " attempts=" + s_Attempt.ToString());
			}
			return;
		}
		if (!held)
		{
			return;
		}
		if (s_SinceReleaseS < RETRY_S)
		{
			return;
		}
		s_Attempt = s_Attempt + 1;
		s_Body = live;
		s_PendingUnlink = true;
		Print("[DayZ_MCP] player_teleport release attempt=" + s_Attempt.ToString() + " vehicle=" + linked.ClassName());
		LinkTo(live, linked);
	}

	// Mission teardown: the pending unlink has no next tick, and the 4_World
	// statics outlive the mission.
	static void Shutdown()
	{
		PlayerBase body;
		if (s_PendingUnlink)
		{
			s_PendingUnlink = false;
			body = s_Body;
			if (body)
			{
				body.UnlinkFromLocalSpace();
			}
		}
		s_Body = null;
		s_Armed = false;
	}
};

modded class PlayerBase
{
	// Server: tells the owner of this body where player_teleport put it. No
	// identity or single player sends nothing and changes nothing.
	void MCPSendTeleported(PlayerIdentity identity, vector position)
	{
		ScriptRPC rpc;
		if (!identity)
		{
			return;
		}
		if (!GetGame() || !GetGame().IsMultiplayer())
		{
			return;
		}
		rpc = new ScriptRPC();
		if (!rpc.Write(position))
		{
			return;
		}
		rpc.Send(this, MCP_RPC_TELEPORTED, true, identity);
	}

	// Client: only the owner of this body, on a client that is no server, arms
	// the watch.
	override void OnRPC(PlayerIdentity sender, int rpc_type, ParamsReadContext ctx)
	{
		vector position;
		PlayerBase owner;
		super.OnRPC(sender, rpc_type, ctx);
		if (rpc_type != MCP_RPC_TELEPORTED)
		{
			return;
		}
		if (!GetGame() || !GetGame().IsClient() || GetGame().IsDedicatedServer() || GetGame().IsServer() || !GetGame().IsMultiplayer())
		{
			return;
		}
		owner = PlayerBase.Cast(GetGame().GetPlayer());
		if (owner != this)
		{
			return;
		}
		if (!ctx.Read(position))
		{
			return;
		}
		MCPTeleportReleaseControl.Begin(position);
	}
};
