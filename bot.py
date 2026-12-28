import os, sqlite3
from datetime import datetime, timedelta, timezone
import discord
from discord import app_commands
from discord.ext import commands, tasks

TOKEN = os.getenv('DISCORD_BOT_TOKEN')
DB_PATH = os.getenv('QUEUE_DB_PATH', 'queue.sqlite3')
DEFAULT_MINUTES = 240
LEGACY_GUILD_ID = 1577940480736501830
intents = discord.Intents.default()
bot = commands.Bot(command_prefix='!', intents=intents)
db = sqlite3.connect(DB_PATH)
db.row_factory = sqlite3.Row

# Rename the prior single-queue membership/session tables before creating the
# new queue_id-based tables. Their rows are copied into the new schema below.
pre_tables = {r['name'] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
if 'queue_members' in pre_tables:
    cols = {r['name'] for r in db.execute('PRAGMA table_info(queue_members)')}
    if 'guild_id' in cols and 'queue_id' not in cols:
        db.execute('ALTER TABLE queue_members RENAME TO legacy_queue_members')
if 'active_sessions' in pre_tables:
    cols = {r['name'] for r in db.execute('PRAGMA table_info(active_sessions)')}
    if 'guild_id' in cols and 'queue_id' not in cols:
        db.execute('ALTER TABLE active_sessions RENAME TO legacy_active_sessions')

# New multi-queue schema. A queue is scoped to a guild and has its own channel,
# capacity, duration, pause state, panel and independent membership/session rows.
db.executescript('''
CREATE TABLE IF NOT EXISTS guild_settings (
 guild_id INTEGER PRIMARY KEY, manager_role_id INTEGER
);
CREATE TABLE IF NOT EXISTS queues (
 id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
 name TEXT NOT NULL, channel_id INTEGER, panel_message_id INTEGER,
 capacity INTEGER NOT NULL DEFAULT 3, duration_minutes INTEGER NOT NULL DEFAULT 240,
 paused INTEGER NOT NULL DEFAULT 0, UNIQUE(guild_id, name)
);
CREATE TABLE IF NOT EXISTS queue_members (
 queue_id INTEGER NOT NULL, user_id INTEGER NOT NULL, position INTEGER NOT NULL,
 PRIMARY KEY(queue_id,user_id)
);
CREATE TABLE IF NOT EXISTS active_sessions (
 queue_id INTEGER NOT NULL, user_id INTEGER NOT NULL, started_at TEXT NOT NULL,
 active_until TEXT, PRIMARY KEY(queue_id,user_id)
);
CREATE TABLE IF NOT EXISTS guests (
 id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, queue_id INTEGER NOT NULL,
 guest_name TEXT NOT NULL COLLATE NOCASE
);
CREATE TABLE IF NOT EXISTS pending_offers (
 queue_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, expires_at TEXT NOT NULL
);
''')

# Migrate the prior single-queue database without discarding queue data.
old_tables = {r['name'] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
if 'queue_state' in old_tables:
    for old in db.execute('SELECT * FROM queue_state').fetchall():
        gid = int(old['guild_id'])
        db.execute('INSERT OR IGNORE INTO guild_settings(guild_id,manager_role_id) VALUES(?,?)',
                   (gid, old['manager_role_id'] if 'manager_role_id' in old.keys() else None))
        cur = db.execute('SELECT id FROM queues WHERE guild_id=? AND name=?', (gid, 'Kargos'))
        row = cur.fetchone()
        if row:
            qid = row['id']
        else:
            cur = db.execute('''INSERT INTO queues(guild_id,name,channel_id,panel_message_id,capacity,duration_minutes,paused)
                                VALUES(?,?,?,?,?,?,?)''',
                             (gid, 'Kargos', old['channel_id'], old['panel_message_id'], 3,
                              old['duration_minutes'] or DEFAULT_MINUTES, old['paused'] or 0))
            qid = cur.lastrowid
        if 'legacy_queue_members' in old_tables:
            for m in db.execute('SELECT user_id,position FROM legacy_queue_members WHERE guild_id=? ORDER BY position', (gid,)).fetchall():
                    db.execute('INSERT OR IGNORE INTO queue_members(queue_id,user_id,position) VALUES(?,?,?)', (qid,m['user_id'],m['position']))
        if 'legacy_active_sessions' in old_tables:
            for a in db.execute('SELECT user_id,started_at,active_until FROM legacy_active_sessions WHERE guild_id=?', (gid,)).fetchall():
                    db.execute('INSERT OR IGNORE INTO active_sessions(queue_id,user_id,started_at,active_until) VALUES(?,?,?,?)', (qid,a['user_id'],a['started_at'],a['active_until']))
# If this is a fresh install, seed the three requested queues for the configured server.
if not db.execute('SELECT 1 FROM queues LIMIT 1').fetchone():
    for name, cap in [('Kargos',3),('DSG 3',5),('DSG 4',4)]:
        db.execute('INSERT OR IGNORE INTO queues(guild_id,name,capacity,duration_minutes) VALUES(?,?,?,?)',
                   (LEGACY_GUILD_ID,name,cap,DEFAULT_MINUTES))
db.commit()


def manager_role_id(gid):
    row = db.execute('SELECT manager_role_id FROM guild_settings WHERE guild_id=?', (gid,)).fetchone()
    return row['manager_role_id'] if row else None

def is_manager_member(gid, member):
    if getattr(member, 'guild_permissions', None) and member.guild_permissions.manage_guild:
        return True
    rid = manager_role_id(gid)
    return bool(rid and isinstance(member, discord.Member) and any(r.id == rid for r in member.roles))

def manager_check():
    async def predicate(interaction):
        return bool(interaction.guild and is_manager_member(interaction.guild.id, interaction.user))
    return app_commands.check(predicate)

def queues_for(gid):
    return db.execute('SELECT * FROM queues WHERE guild_id=? ORDER BY name COLLATE NOCASE', (gid,)).fetchall()
def get_queue(gid, qid):
    return db.execute('SELECT * FROM queues WHERE guild_id=? AND id=?', (gid,qid)).fetchone()
def get_active(qid):
    return db.execute('SELECT user_id,started_at,active_until FROM active_sessions WHERE queue_id=? ORDER BY started_at', (qid,)).fetchall()
def get_waiting(qid):
    return db.execute('SELECT user_id FROM queue_members WHERE queue_id=? ORDER BY position', (qid,)).fetchall()
def set_waiting(qid, ids):
    db.execute('DELETE FROM queue_members WHERE queue_id=?', (qid,))
    for i, uid in enumerate(ids,1): db.execute('INSERT INTO queue_members(queue_id,user_id,position) VALUES(?,?,?)',(qid,uid,i))
    db.commit()
def fmt_duration(minutes):
    h,m=divmod(minutes,60); return f'{h}h {m}m' if m else f'{h}h'
def display_identity(uid):
    if uid < 0:
        guest=db.execute('SELECT guest_name FROM guests WHERE id=?',(-uid,)).fetchone()
        return f'**Guest: {discord.utils.escape_markdown(guest["guest_name"])}**' if guest else '**Guest**'
    return f'<@{uid}>'
def queue_by_name(gid, name):
    return db.execute('SELECT * FROM queues WHERE guild_id=? AND name=? COLLATE NOCASE',(gid,name)).fetchone()

def build_embed(q):
    active=get_active(q['id']); waiting=get_waiting(q['id'])
    embed=discord.Embed(title=f'🍁 {q["name"]} Farming Queue',
        description=f'Up to {q["capacity"]} players can farm {q["name"]} at the same time.', color=discord.Color.gold())
    embed.add_field(name='Map status', value='⏸️ Paused' if q['paused'] else ('🟢 Available' if len(active)<q['capacity'] else '🟠 All slots full'), inline=True)
    embed.add_field(name='Occupied slots',value=f'**{len(active)}/{q["capacity"]}**',inline=True)
    embed.add_field(name='Session length',value=fmt_duration(q['duration_minutes']),inline=True)
    lines=[]
    for i in range(q['capacity']):
        if i<len(active):
            a=active[i]
            if a['active_until'] is None: rem='Unlimited (Queue Manager)'
            else:
                sec=max(0,int((datetime.fromisoformat(a['active_until'])-datetime.now(timezone.utc)).total_seconds()))
                rem=f'{sec//3600}h {(sec%3600)//60}m left'
            lines.append(f'**Slot {i+1}:** {display_identity(a["user_id"])} — {rem}')
        else: lines.append(f'**Slot {i+1}:** Available')
    embed.add_field(name='Currently farming',value='\n'.join(lines),inline=False)
    if waiting: embed.add_field(name=f'Waiting list ({len(waiting)})',value='\n'.join(f'**{i}.** {display_identity(r["user_id"])}' for i,r in enumerate(waiting,1)),inline=False)
    else: embed.add_field(name='Waiting list',value='Nobody is waiting.',inline=False)
    embed.set_footer(text='First come, first served • Finish early to free a slot')
    return embed

async def get_channel(cid):
    ch=bot.get_channel(cid)
    if ch is None:
        try: ch=await bot.fetch_channel(cid)
        except (discord.NotFound,discord.Forbidden,discord.HTTPException): return None
    return ch
async def refresh_panel(qid):
    q=db.execute('SELECT * FROM queues WHERE id=?',(qid,)).fetchone()
    if not q or not q['channel_id'] or not q['panel_message_id']: return
    ch=await get_channel(q['channel_id'])
    if not ch: return
    try:
        msg=await ch.fetch_message(q['panel_message_id'])
        await msg.edit(embed=build_embed(q),view=QueuePanel(qid))
    except (discord.NotFound,discord.Forbidden,discord.HTTPException): pass
async def notify(qid, msg):
    q=db.execute('SELECT * FROM queues WHERE id=?',(qid,)).fetchone()
    if q and q['channel_id']:
        ch=await get_channel(q['channel_id'])
        if ch:
            try: await ch.send(msg, delete_after=300)
            except (discord.Forbidden,discord.HTTPException): pass
class PositionOfferView(discord.ui.View):
    def __init__(self, qid, uid):
        super().__init__(timeout=None)
        self.qid=qid; self.uid=uid
        button=discord.ui.Button(label='Accept Position', style=discord.ButtonStyle.success, emoji='✅', custom_id=f'mqoffer:{qid}:{uid}')
        button.callback=self.accept
        self.add_item(button)
    async def accept(self, interaction: discord.Interaction):
        if interaction.user.id != self.uid:
            return await interaction.response.send_message('This position offer is for another player.', ephemeral=True)
        row=db.execute('SELECT user_id,expires_at FROM pending_offers WHERE queue_id=?',(self.qid,)).fetchone()
        if not row or row['user_id'] != self.uid:
            return await interaction.response.send_message('This position offer is no longer available.', ephemeral=True)
        if datetime.fromisoformat(row['expires_at']) <= datetime.now(timezone.utc):
            db.execute('DELETE FROM pending_offers WHERE queue_id=?',(self.qid,)); db.commit()
            await interaction.response.send_message('Your 2-minute acceptance window has expired.', ephemeral=True)
            await fill_slots(self.qid); return
        q=db.execute('SELECT * FROM queues WHERE id=?',(self.qid,)).fetchone()
        if not q or is_active_anywhere(q['guild_id'],self.uid):
            db.execute('DELETE FROM pending_offers WHERE queue_id=?',(self.qid,)); db.commit()
            return await interaction.response.send_message('You can no longer accept this position.', ephemeral=True)
        member=interaction.user; unlimited=is_manager_member(q['guild_id'],member)
        minutes=session_minutes(q['guild_id'],member,q['duration_minutes'])
        now=datetime.now(timezone.utc); end=None if unlimited else (now+timedelta(minutes=minutes)).isoformat()
        db.execute('INSERT INTO active_sessions(queue_id,user_id,started_at,active_until) VALUES(?,?,?,?)',(self.qid,self.uid,now.isoformat(),end))
        db.execute('DELETE FROM pending_offers WHERE queue_id=?',(self.qid,)); db.commit()
        await remove_from_other_waitlists(q['guild_id'],self.uid,self.qid)
        await interaction.response.edit_message(content=f'✅ {member.mention} accepted the {q["name"]} position. Your session has started.',view=None)
        await notify(self.qid,f'🍁 {member.mention} accepted their {q["name"]} slot. Session: **{"Unlimited (Queue Manager)" if unlimited else fmt_duration(minutes)}**.')
        await refresh_panel(self.qid); await fill_slots(self.qid)

async def offer_next(qid):
    q=db.execute('SELECT * FROM queues WHERE id=?',(qid,)).fetchone()
    if not q or q['paused'] or db.execute('SELECT 1 FROM pending_offers WHERE queue_id=?',(qid,)).fetchone(): return
    if len(get_active(qid)) >= q['capacity']: return
    waiting=sort_waiting_ids(qid,[r['user_id'] for r in get_waiting(qid)])
    guild=bot.get_guild(q['guild_id'])
    while waiting:
        uid=waiting.pop(0); member=guild.get_member(uid) if guild and uid>0 else None
        if guild and uid>0 and member is None:
            try: member=await guild.fetch_member(uid)
            except (discord.NotFound,discord.Forbidden,discord.HTTPException): member=None
        if uid>0 and (member is None or is_active_anywhere(q['guild_id'],uid)): continue
        set_waiting(qid,waiting)
        expires=(datetime.now(timezone.utc)+timedelta(minutes=2)).isoformat()
        db.execute('INSERT OR REPLACE INTO pending_offers(queue_id,user_id,expires_at) VALUES(?,?,?)',(qid,uid,expires)); db.commit()
        channel=await get_channel(q['channel_id']) if q['channel_id'] else None
        if channel:
            try: await channel.send(f'⏳ {display_identity(uid)} your **{q["name"]}** position is ready! You have **2 minutes** to accept.',view=PositionOfferView(qid,uid),delete_after=300)
            except (discord.Forbidden,discord.HTTPException): pass
        await refresh_panel(qid); return
    set_waiting(qid,waiting); await refresh_panel(qid)

async def fill_slots(qid):
    q=db.execute('SELECT * FROM queues WHERE id=?',(qid,)).fetchone()
    if not q: return
    if q['paused']: await refresh_panel(qid); return
    if len(get_active(qid)) < q['capacity']:
        await offer_next(qid)
    await refresh_panel(qid)

async def finish_player(qid,uid):
    cur=db.execute('DELETE FROM active_sessions WHERE queue_id=? AND user_id=?',(qid,uid)); db.commit()
    if cur.rowcount: await fill_slots(qid); return True
    return False

class QueuePanel(discord.ui.View):
    def __init__(self,qid):
        super().__init__(timeout=None); self.qid=qid
        actions=[('Join Queue',discord.ButtonStyle.success,'join','➕'),('Leave Queue',discord.ButtonStyle.danger,'leave','🚪'),('My Position',discord.ButtonStyle.secondary,'position','🔎'),('Finish Early',discord.ButtonStyle.primary,'finish','🏁')]
        for label,style,action,emoji in actions:
            b=discord.ui.Button(label=label,style=style,emoji=emoji,custom_id=f'mq:{qid}:{action}')
            b.callback=self._callback(action); self.add_item(b)
    def _callback(self,action):
        async def callback(interaction):
            if not interaction.guild: return await interaction.response.send_message('Use this in the server.',ephemeral=True)
            q=db.execute('SELECT * FROM queues WHERE id=? AND guild_id=?',(self.qid,interaction.guild.id)).fetchone()
            if not q: return await interaction.response.send_message('This queue no longer exists.',ephemeral=True)
            uid=interaction.user.id; active=get_active(self.qid); ids=[r['user_id'] for r in get_waiting(self.qid)]
            if action=='join':
                if q['paused']: return await interaction.response.send_message('This queue is paused.',ephemeral=True)
                if any(r['user_id']==uid for r in active): return await interaction.response.send_message(f"You're already farming {q['name']}.",ephemeral=True)
                if uid in ids: return await interaction.response.send_message(f'You are already waiting at position **{ids.index(uid)+1}**.',ephemeral=True)
                if len(active)<q['capacity']:
                    now=datetime.now(timezone.utc); unlimited=is_manager_member(q['guild_id'],interaction.user); end=None if unlimited else (now+timedelta(minutes=q['duration_minutes'])).isoformat()
                    db.execute('INSERT INTO active_sessions VALUES(?,?,?,?)',(self.qid,uid,now.isoformat(),end)); db.commit()
                    await interaction.response.send_message(f'You are now farming {q["name"]}! Session: **{"Unlimited (Queue Manager)" if unlimited else fmt_duration(q["duration_minutes"])}**.',ephemeral=True)
                    await notify(self.qid,f'🍁 <@{uid}> has started farming {q["name"]}.')
                else:
                    ids.append(uid); set_waiting(self.qid,ids)
                    await interaction.response.send_message(f'All {q["capacity"]} slots are occupied. You are waiting at position **{len(ids)}**.',ephemeral=True)
            elif action=='leave':
                if uid in ids:
                    ids.remove(uid); set_waiting(self.qid,ids); await interaction.response.send_message(f"You've left the {q['name']} waiting list.",ephemeral=True)
                elif any(r['user_id']==uid for r in active): return await interaction.response.send_message('You are farming. Use Finish Early to free your slot.',ephemeral=True)
                else: return await interaction.response.send_message(f"You're not in the {q['name']} queue.",ephemeral=True)
            elif action=='position':
                if any(r['user_id']==uid for r in active):
                    slot=next(i for i,r in enumerate(active,1) if r['user_id']==uid); await interaction.response.send_message(f'You are farming in slot **{slot}**.',ephemeral=True)
                elif uid in ids: await interaction.response.send_message(f'Your waiting-list position is **{ids.index(uid)+1}** of **{len(ids)}**.',ephemeral=True)
                else: await interaction.response.send_message(f"You're not in the {q['name']} queue.",ephemeral=True)
                return
            else:
                if await finish_player(self.qid,uid): await interaction.response.send_message('Your slot is free. The next waiting player has been called if available.',ephemeral=True)
                else: await interaction.response.send_message(f"You're not currently using a {q['name']} slot.",ephemeral=True)
                return
            await refresh_panel(self.qid)
        return callback

class QueueAdmin(app_commands.Group):
    def __init__(self): super().__init__(name='queue',description='Manage farming queues')
    @app_commands.command(name='create',description='Create a map queue using a channel you already created')
    @app_commands.describe(name='Map name',channel='Text channel for this queue',capacity='Maximum simultaneous farmers (1–25)')
    @manager_check()
    async def create(self,interaction:discord.Interaction,name:str,channel:discord.TextChannel,capacity:app_commands.Range[int,1,25]):
        if not interaction.guild: return await interaction.response.send_message('Server only.',ephemeral=True)
        name=name.strip()
        if not name or len(name)>80: return await interaction.response.send_message('Map name must be 1–80 characters.',ephemeral=True)
        if queue_by_name(interaction.guild.id,name): return await interaction.response.send_message('A queue with that map name already exists.',ephemeral=True)
        cur=db.execute('INSERT INTO queues(guild_id,name,channel_id,capacity,duration_minutes) VALUES(?,?,?,?,?)',(interaction.guild.id,name,channel.id,capacity,DEFAULT_MINUTES)); qid=cur.lastrowid; db.commit()
        await interaction.response.defer(ephemeral=True)
        msg=await channel.send(embed=build_embed(db.execute('SELECT * FROM queues WHERE id=?',(qid,)).fetchone()),view=QueuePanel(qid))
        db.execute('UPDATE queues SET panel_message_id=? WHERE id=?',(msg.id,qid)); db.commit()
        await interaction.followup.send(f'Created **{name}** queue in {channel.mention} with **{capacity}** active slots.',ephemeral=True)
    @app_commands.command(name='guest',description='Add a non-Discord guest to a map queue')
    @app_commands.describe(name='Map queue name',guest_name='Guest character or display name')
    @manager_check()
    async def guest(self,interaction:discord.Interaction,name:str,guest_name:str):
        if not interaction.guild: return await interaction.response.send_message('Server only.',ephemeral=True)
        q=queue_by_name(interaction.guild.id,name)
        if not q: return await interaction.response.send_message('I could not find that map queue. Use /queue list.',ephemeral=True)
        guest_name=guest_name.strip()
        if not guest_name or len(guest_name)>60: return await interaction.response.send_message('Guest name must be 1–60 characters.',ephemeral=True)
        if db.execute('SELECT 1 FROM guests WHERE queue_id=? AND guest_name=? COLLATE NOCASE',(q['id'],guest_name)).fetchone():
            return await interaction.response.send_message(f'A guest named **{discord.utils.escape_markdown(guest_name)}** is already in {q["name"]}.',ephemeral=True)
        cur=db.execute('INSERT INTO guests(guild_id,queue_id,guest_name) VALUES(?,?,?)',(interaction.guild.id,q['id'],guest_name))
        uid=-cur.lastrowid
        active=get_active(q['id']); waiting=[r['user_id'] for r in get_waiting(q['id'])]
        if len(active)<q['capacity'] and not q['paused']:
            now=datetime.now(timezone.utc); end=(now+timedelta(minutes=q['duration_minutes'])).isoformat()
            db.execute('INSERT INTO active_sessions(queue_id,user_id,started_at,active_until) VALUES(?,?,?,?)',(q['id'],uid,now.isoformat(),end)); db.commit()
            status=f'added to an active slot for **{fmt_duration(q["duration_minutes"])}**'
            await notify(q['id'],f'🍁 Guest **{discord.utils.escape_markdown(guest_name)}** has started farming {q["name"]}.')
        else:
            waiting.append(uid); set_waiting(q['id'],waiting); db.commit()
            status=f'added to the waiting list at position **{len(waiting)}**'
        await refresh_panel(q['id'])
        await interaction.response.send_message(f'Added guest **{discord.utils.escape_markdown(guest_name)}** to {q["name"]}: {status}. Guests count toward the map capacity.',ephemeral=True)
    @app_commands.command(name='guest-remove',description='Remove a guest from a map queue')
    @app_commands.describe(name='Map queue name',guest_name='Guest name to remove')
    @manager_check()
    async def guest_remove(self,interaction:discord.Interaction,name:str,guest_name:str):
        if not interaction.guild: return await interaction.response.send_message('Server only.',ephemeral=True)
        q=queue_by_name(interaction.guild.id,name)
        if not q: return await interaction.response.send_message('I could not find that map queue.',ephemeral=True)
        row=db.execute('SELECT id,guest_name FROM guests WHERE queue_id=? AND guest_name=? COLLATE NOCASE',(q['id'],guest_name.strip())).fetchone()
        if not row: return await interaction.response.send_message(f'Guest **{discord.utils.escape_markdown(guest_name)}** was not found in {q["name"]}.',ephemeral=True)
        uid=-row['id']
        db.execute('DELETE FROM active_sessions WHERE queue_id=? AND user_id=?',(q['id'],uid))
        waiting=[r['user_id'] for r in get_waiting(q['id'])]
        if uid in waiting: waiting.remove(uid); set_waiting(q['id'],waiting)
        db.execute('DELETE FROM guests WHERE id=?',(row['id'],)); db.commit()
        await fill_slots(q['id'])
        await notify(q['id'],f'⛔ Guest **{discord.utils.escape_markdown(row["guest_name"])}** was removed from {q["name"]} by {interaction.user.mention}.')
        await interaction.response.send_message(f'Removed guest **{discord.utils.escape_markdown(row["guest_name"])}** from {q["name"]}.',ephemeral=True)
    @app_commands.command(name='settings',description='Change a map queue capacity or default session duration')
    @app_commands.describe(name='Existing map queue name',capacity='New active-player limit',minutes='New regular-player session duration in minutes')
    @manager_check()
    async def settings(self,interaction:discord.Interaction,name:str,capacity:app_commands.Range[int,1,25]=None,minutes:app_commands.Range[int,1,1440]=None):
        if not interaction.guild: return await interaction.response.send_message('Server only.',ephemeral=True)
        q=queue_by_name(interaction.guild.id,name)
        if not q: return await interaction.response.send_message('I could not find that map queue.',ephemeral=True)
        if capacity is None and minutes is None: return await interaction.response.send_message('Provide a new capacity, session duration, or both.',ephemeral=True)
        fields=[]; vals=[]
        if capacity is not None: fields.append('capacity=?'); vals.append(capacity)
        if minutes is not None: fields.append('duration_minutes=?'); vals.append(minutes)
        db.execute(f'UPDATE queues SET {", ".join(fields)} WHERE id=?',(*vals,q['id'])); db.commit()
        await refresh_panel(q['id'])
        await interaction.response.send_message(f'Updated **{q["name"]}** queue settings.',ephemeral=True)
    @app_commands.command(name='duration',description='Set the regular-player session duration for a map queue')
    @app_commands.describe(name='Existing map queue name',minutes='Session duration in minutes (1–1440)')
    @manager_check()
    async def duration(self,interaction:discord.Interaction,name:str,minutes:app_commands.Range[int,1,1440]):
        if not interaction.guild: return await interaction.response.send_message('Server only.',ephemeral=True)
        q=queue_by_name(interaction.guild.id,name)
        if not q: return await interaction.response.send_message('I could not find that map queue. Use /queue list.',ephemeral=True)
        db.execute('UPDATE queues SET duration_minutes=? WHERE id=?',(minutes,q['id'])); db.commit()
        await refresh_panel(q['id'])
        await interaction.response.send_message(f"Updated **{q['name']}** regular-player session duration to **{fmt_duration(minutes)}**. Existing active sessions keep their current end times; this applies to new sessions.",ephemeral=True)
    @app_commands.command(name='list',description='List all map queues in this server')
    async def list_queues(self,interaction:discord.Interaction):
        if not interaction.guild: return await interaction.response.send_message('Server only.',ephemeral=True)
        qs=queues_for(interaction.guild.id)
        if not qs: return await interaction.response.send_message('No queues have been created yet.',ephemeral=True)
        lines=[]
        for q in qs:
            ch=f'<#{q["channel_id"]}>' if q['channel_id'] else 'No channel assigned'
            lines.append(f'**{q["name"]}** — {len(get_active(q["id"]))}/{q["capacity"]} active — {ch}')
        await interaction.response.send_message('\n'.join(lines),ephemeral=True)
    @app_commands.command(name='setup',description='Post or refresh a queue panel in this channel')
    @app_commands.describe(name='Existing map queue name')
    @manager_check()
    async def setup(self,interaction:discord.Interaction,name:str):
        if not interaction.guild or not isinstance(interaction.channel,discord.TextChannel): return await interaction.response.send_message('Run this in a text channel.',ephemeral=True)
        q=queue_by_name(interaction.guild.id,name)
        if not q: return await interaction.response.send_message('Queue not found. Use /queue create first.',ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        msg=await interaction.channel.send(embed=build_embed(q),view=QueuePanel(q['id']))
        db.execute('UPDATE queues SET channel_id=?,panel_message_id=? WHERE id=?',(interaction.channel.id,msg.id,q['id'])); db.commit()
        await interaction.followup.send(f'Posted **{q["name"]}** panel in this channel.',ephemeral=True)
    @app_commands.command(name='manager-role',description='Set the shared Queue Manager role')
    @app_commands.describe(role='Discord role allowed to manage every map queue')
    @app_commands.checks.has_permissions(manage_guild=True)
    async def manager_role(self,interaction:discord.Interaction,role:discord.Role):
        db.execute('INSERT INTO guild_settings(guild_id,manager_role_id) VALUES(?,?) ON CONFLICT(guild_id) DO UPDATE SET manager_role_id=excluded.manager_role_id',(interaction.guild.id,role.id)); db.commit()
        await interaction.response.send_message(f'{role.mention} can now manage all map queues. Server administrators can also manage them.',ephemeral=True)
    async def find_queue(self,interaction,name):
        q=queue_by_name(interaction.guild.id,name) if interaction.guild else None
        if not q: await interaction.response.send_message('Queue not found. Use /queue list to see available maps.',ephemeral=True)
        return q
    @app_commands.command(name='pause',description='Pause a map queue')
    @app_commands.describe(name='Map queue name')
    @manager_check()
    async def pause(self,interaction:discord.Interaction,name:str):
        q=await self.find_queue(interaction,name)
        if q: db.execute('UPDATE queues SET paused=1 WHERE id=?',(q['id'],)); db.commit(); await refresh_panel(q['id']); await interaction.response.send_message(f'Paused **{q["name"]}**. Current sessions continue.',ephemeral=True)
    @app_commands.command(name='resume',description='Resume a map queue')
    @app_commands.describe(name='Map queue name')
    @manager_check()
    async def resume(self,interaction:discord.Interaction,name:str):
        q=await self.find_queue(interaction,name)
        if q: db.execute('UPDATE queues SET paused=0 WHERE id=?',(q['id'],)); db.commit(); await fill_slots(q['id']); await interaction.response.send_message(f'Resumed **{q["name"]}**.',ephemeral=True)
    @app_commands.command(name='kick',description='End a specific active farmer in a map queue')
    @app_commands.describe(name='Map queue name',member='Active player to remove')
    @manager_check()
    async def kick(self,interaction:discord.Interaction,name:str,member:discord.Member):
        q=await self.find_queue(interaction,name)
        if not q: return
        if not any(a['user_id']==member.id for a in get_active(q['id'])): return await interaction.response.send_message(f'{member.mention} is not farming {q["name"]}.',ephemeral=True)
        await interaction.response.defer(ephemeral=True); await finish_player(q['id'],member.id); await notify(q['id'],f'⛔ {member.mention} was removed from {q["name"]} by {interaction.user.mention}.'); await interaction.followup.send(f'Ended {member.mention}’s {q["name"]} session.',ephemeral=True)
    @app_commands.command(name='remove',description='Remove someone from a map waiting list')
    @app_commands.describe(name='Map queue name',member='Waiting player to remove')
    @manager_check()
    async def remove(self,interaction:discord.Interaction,name:str,member:discord.Member):
        q=await self.find_queue(interaction,name)
        if not q: return
        ids=[r['user_id'] for r in get_waiting(q['id'])]
        if member.id not in ids: return await interaction.response.send_message(f'{member.mention} is not waiting for {q["name"]}.',ephemeral=True)
        ids.remove(member.id); set_waiting(q['id'],ids); await refresh_panel(q['id']); await interaction.response.send_message(f'Removed {member.mention} from {q["name"]}.',ephemeral=True)
    @app_commands.command(name='replace',description='Replace an active player or guest with a waiting Discord member')
    @app_commands.describe(name='Map queue name',active_member='Active Discord mention/ID or exact guest name',waiting_member='Discord member on the waiting list')
    @manager_check()
    async def replace(self,interaction:discord.Interaction,name:str,active_member:str,waiting_member:discord.Member):
        q=await self.find_queue(interaction,name)
        if not q: return
        active_text=active_member.strip()
        active_uid=None
        # Accept an active Discord member as a mention or numeric ID.
        digits=''.join(ch for ch in active_text if ch.isdigit())
        if digits and (active_text.startswith('<@') or active_text.isdigit()):
            candidate=int(digits)
            if any(a['user_id']==candidate for a in get_active(q['id'])):
                active_uid=candidate
        # Otherwise resolve an exact guest character/display name.
        guest_row=None
        if active_uid is None:
            guest_row=db.execute('SELECT id,guest_name FROM guests WHERE queue_id=? AND guest_name=? COLLATE NOCASE',(q['id'],active_text)).fetchone()
            if guest_row:
                candidate=-guest_row['id']
                if any(a['user_id']==candidate for a in get_active(q['id'])):
                    active_uid=candidate
        if active_uid is None:
            return await interaction.response.send_message(f'Could not find an active player or guest named **{discord.utils.escape_markdown(active_text)}** in {q["name"]}.',ephemeral=True)
        wids=[r['user_id'] for r in get_waiting(q['id'])]
        if waiting_member.id not in wids:
            return await interaction.response.send_message(f'{waiting_member.mention} is not on the {q["name"]} waiting list.',ephemeral=True)
        old_label=(f'Guest **{discord.utils.escape_markdown(guest_row["guest_name"])}**' if active_uid < 0 and guest_row else f'<@{active_uid}>')
        await interaction.response.defer(ephemeral=True)
        db.execute('DELETE FROM active_sessions WHERE queue_id=? AND user_id=?',(q['id'],active_uid))
        if active_uid < 0:
            db.execute('DELETE FROM guests WHERE id=?',(abs(active_uid),))
        wids.remove(waiting_member.id); set_waiting(q['id'],wids)
        unlimited=is_manager_member(q['guild_id'],waiting_member); now=datetime.now(timezone.utc); end=None if unlimited else (now+timedelta(minutes=q['duration_minutes'])).isoformat()
        db.execute('INSERT INTO active_sessions VALUES(?,?,?,?)',(q['id'],waiting_member.id,now.isoformat(),end)); db.commit(); await refresh_panel(q['id'])
        await notify(q['id'],f'🔄 {old_label} was replaced by {waiting_member.mention} in {q["name"]} by {interaction.user.mention}.')
        await interaction.followup.send(f'Replaced {old_label} with {waiting_member.mention} in {q["name"]}. The replacement received a fresh session.',ephemeral=True)
    @app_commands.command(name='transfer',description='Assign an open slot to a player in a map queue')
    @app_commands.describe(name='Map queue name',member='Player to assign')
    @manager_check()
    async def transfer(self,interaction:discord.Interaction,name:str,member:discord.Member):
        q=await self.find_queue(interaction,name)
        if not q: return
        if q['paused']: return await interaction.response.send_message('Queue is paused.',ephemeral=True)
        if len(get_active(q['id']))>=q['capacity']: return await interaction.response.send_message('All slots are occupied.',ephemeral=True)
        if any(a['user_id']==member.id for a in get_active(q['id'])): return await interaction.response.send_message('That player is already active.',ephemeral=True)
        ids=[r['user_id'] for r in get_waiting(q['id'])]
        if member.id in ids: ids.remove(member.id); set_waiting(q['id'],ids)
        unlimited=is_manager_member(q['guild_id'],member); now=datetime.now(timezone.utc); end=None if unlimited else (now+timedelta(minutes=q['duration_minutes'])).isoformat()
        db.execute('INSERT INTO active_sessions VALUES(?,?,?,?)',(q['id'],member.id,now.isoformat(),end)); db.commit(); await refresh_panel(q['id']); await notify(q['id'],f'🍁 {member.mention} was assigned a {q["name"]} slot by {interaction.user.mention}.')
        await interaction.response.send_message(f'Assigned {member.mention} to {q["name"]}.',ephemeral=True)
    @app_commands.command(name='next',description='End the earliest-ending active session in a map queue')
    @app_commands.describe(name='Map queue name')
    @manager_check()
    async def next(self,interaction:discord.Interaction,name:str):
        q=await self.find_queue(interaction,name)
        if not q: return
        active=get_active(q['id'])
        if not active: return await interaction.response.send_message('No one is currently farming.',ephemeral=True)
        first=min(active,key=lambda r:(r['active_until'] is None,r['active_until'] or '')); await finish_player(q['id'],first['user_id']); await interaction.response.send_message(f'Ended <@{first["user_id"]}>’s {q["name"]} session.',ephemeral=True)
    @app_commands.command(name='clear',description='Clear all active and waiting players from a map queue')
    @app_commands.describe(name='Map queue name')
    @manager_check()
    async def clear(self,interaction:discord.Interaction,name:str):
        q=await self.find_queue(interaction,name)
        if not q: return
        db.execute('DELETE FROM queue_members WHERE queue_id=?',(q['id'],)); db.execute('DELETE FROM active_sessions WHERE queue_id=?',(q['id'],)); db.execute('DELETE FROM guests WHERE queue_id=?',(q['id'],)); db.commit(); await refresh_panel(q['id']); await interaction.response.send_message(f'Cleared **{q["name"]}** queue.',ephemeral=True)

bot.tree.add_command(QueueAdmin())

@tasks.loop(seconds=15)
async def timer_check():
    now_dt=datetime.now(timezone.utc)
    expired_offers=db.execute('SELECT queue_id,user_id FROM pending_offers WHERE expires_at<=?',(now_dt.isoformat(),)).fetchall()
    for offer in expired_offers:
        db.execute('DELETE FROM pending_offers WHERE queue_id=? AND user_id=?',(offer['queue_id'],offer['user_id'])); db.commit()
        await notify(offer['queue_id'],f'⌛ {display_identity(offer["user_id"])} did not accept within 2 minutes and was skipped.')
        await fill_slots(offer['queue_id'])
    now=now_dt.isoformat()
    expired=db.execute('SELECT queue_id,user_id FROM active_sessions WHERE active_until IS NOT NULL AND active_until<=?',(now,)).fetchall()
    for r in expired:
        q=db.execute('SELECT name FROM queues WHERE id=?',(r['queue_id'],)).fetchone()
        if await finish_player(r['queue_id'],r['user_id']): await notify(r['queue_id'],f'⏰ {display_identity(r["user_id"])}’s {q["name"]} farming session has ended.')

@bot.event
async def on_ready():
    # Register persistent views for all previously-created queue panels.
    for r in db.execute('SELECT id FROM queues WHERE panel_message_id IS NOT NULL').fetchall():
        bot.add_view(QueuePanel(r['id']))
        await refresh_panel(r['id'])
    for offer in db.execute('SELECT queue_id,user_id FROM pending_offers').fetchall():
        bot.add_view(PositionOfferView(offer['queue_id'],offer['user_id']))
    try:
        target=discord.Object(id=LEGACY_GUILD_ID); bot.tree.copy_global_to(guild=target); synced=await bot.tree.sync(guild=target)
        print(f'Synced {len(synced)} slash commands to Strike [Classic World].')
    except Exception as exc: print(f'Slash command sync failed: {exc}')
    if not timer_check.is_running(): timer_check.start()
    print(f'Logged in as {bot.user}. Multi-queue mode ready.')

if not TOKEN: raise RuntimeError('Set DISCORD_BOT_TOKEN in your environment before starting the bot.')
bot.run(TOKEN)
