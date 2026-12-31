# ZenXCloud × VampireNodes

[Join Vampire Nodes](https://discord.gg/tKa9beGMFs) · IPv4 provided by [www.vampirenodes.com](https://www.vampirenodes.com)

A Discord bot that assigns shared public IPv4 ports to existing Linux VPSs through the Vampire Nodes provisioning API. Members send `/req` to the bot in a DM. A server administrator or a trusted reviewer checks the invite tracker and approves or declines the request in a staff channel.

**Install the same bot in both servers.** Staff commands and the request log belong to the IPv4 server (`1547198576684306532`). Every recipient must also be a member of Vampire Nodes (`1487102853846798416`). The bot checks both memberships on each DM request and again before assigning, adding ports or renewing. If a membership cannot be verified, no purchase goes through. Vampire Nodes administrators do not get IPv4 staff access through that membership. Leaving after assignment does not trigger early deletion. The 28-day expiry still applies.

| Purchase | Cost | What changes |
| --- | --- | --- |
| First IPv4 assignment | 4 unused invites | 20 public ports for 28 days |
| Extra ports on an active lease | 1 unused invite per pair | 2 more ports on the same node. The expiry stays the same. |
| Renewal before expiry | 4 unused invites | 28 days added to the existing end date for the main IP and all its extra ports |

**One active lease per member.** The gateway shares its IPv4 across VPSs. Each member gets their own port set and private setup command. The bot does not create a VM or a dedicated IP.

When someone sends `/req` before joining Vampire Nodes, the bot shows a **Join Vampire Nodes** button. After joining and completing any screening, the member can send `/req` again. No request is logged or invites spent until the membership check passes.

## Update an existing Docker installation

Run these commands in your existing `zenx-ip-bot` directory. Keep the existing `.env` and database volume. The invite, website and branding are built in.

```sh
git pull --ff-only origin main
docker compose up -d --build bot
docker compose logs --tail=50 -f bot
```

**The first startup after this update automatically sends a private dashboard message to each eligible existing lease holder.** The bot checks both server memberships and matches the stored node ID, name and ports against the gateway. It skips the main node, unassigned nodes and expired leases. The message costs no invites and leaves the IP, ports and expiry unchanged. No new `.env` settings are needed.

Look for `Dashboard delivery complete` in the logs. It shows the number of messages with a token, messages with instructions only and skipped deliveries. Press Ctrl+C to stop viewing logs while the bot keeps running. Successful deliveries are recorded by lease ID so restarts do not send them again. If a member had DMs disabled, they can enable them and use `/dashboard` in a DM to the bot.

### If Docker Hub times out during an update

If this VPS already built the bot and still has its image, the dashboard update can reuse it. Run this in the same directory and Compose project as the previous installation. The command loads five Python files read-only and keeps the same `.env` and `leases` volume. It skips the image build and pull.

```sh
cd ~/zenx-ip-bot && git pull --ff-only origin main && docker compose -f compose.yaml -f compose.cached.yaml up -d --no-build --pull never --force-recreate bot && docker compose logs --tail=50 -f bot
```

Keep the source files in place while using this option. Run the same command after pulling further code changes. Once Docker Hub is reachable, use `docker compose up -d --build bot` to put the updated code in the image. A fresh installation or a change to the Dockerfile or Python dependencies requires a build. Keep the existing database volume to preserve assignments and delivery records.

## Dashboard login for members

Open the [ZenX IP dashboard](https://zenx-ip.vampirenodes.in/), select **Node / Reseller** and paste the **node token** from your private setup message. Keep it private. You can send `/dashboard` in a DM to the bot to retrieve your own active lease's login again. No reinstall is needed.

If the gateway hides the token, use the value after `--token` in your original private install command or ask staff for help. The bot stores delivery status in SQLite and keeps node tokens out of the database, staff channel and logs.

## Install on your VPS

Use a separate Discord application for this bot. It syncs its own global DM command and server commands on startup.

1. Create a bot in the [Discord Developer Portal](https://discord.com/developers/applications). Copy the bot token to the VPS. Install it on both servers with the `bot` and `applications.commands` scopes. The bot uses the standard Guilds intent and fetches individual members by ID. You can leave privileged intents off.
2. Create a private **text channel** for staff on the IPv4 server. Allow reviewers to see it. Give the bot View Channel, Send Messages, Embed Links and Read Message History there. The bot does not need Administrator. Enable Developer Mode in your Discord settings to copy the channel ID.
3. Have your gateway key ready. A reseller key needs a pool that covers the port sets below. For a gateway admin key, set `RESELLER_ID` if assigning from a particular reseller pool. Check the gateway's management ports and list any you want skipped in `EXCLUDED_PORTS`.
4. Clone the public repository on your VPS. No GitHub sign-in or access token is needed.

```sh
git clone https://github.com/Vngitakash/zenx-ip-bot.git
cd zenx-ip-bot
```

5. Create your private configuration and fill in `DISCORD_TOKEN`, `LOG_CHANNEL_ID` and `API_KEY`. Both server IDs and the gateway URL are already set. The copy command preserves an existing `.env`.

```sh
cp -n .env.example .env
chmod 600 .env
nano .env
```

| Variable | Value |
| --- | --- |
| `DISCORD_TOKEN` | Discord bot token |
| `GUILD_ID` | IPv4 server, preset to `1547198576684306532` |
| `REQUIRED_GUILD_ID` | Vampire Nodes, preset to `1487102853846798416` |
| `LOG_CHANNEL_ID` | Private staff text channel ID |
| `API_KEY` | Provisioning key, without the word Bearer |
| `API_BASE_URL` | Defaults to `https://zenx-ip.vampirenodes.in/`. The bot appends `/api`. |
| `RESELLER_ID` | Leave blank unless an admin API key needs to allocate from a specific reseller pool. |
| `AUTO_FORWARD` | Defaults to `true`. Use `false` if you want to configure forwarding rules manually. |
| `EXCLUDED_PORTS` | Optional list such as `22,80,443,20000-20019`. An excluded base port skips its entire group. |

### Start with Docker Compose

Run these commands in the bot directory on a host with Docker and the Compose plugin. The read-only API check accepts lists and objects keyed by node ID. It reads `GET /api/nodes` and can confirm the inventory using the dashboard's `GET /api/overview` if the first response has no recognizable collection. It prints the source and visible node count. An invalid record or conflicting ID blocks allocation.

```sh
docker compose build
docker compose run --rm bot python bot.py --check-discord
docker compose run --rm bot python bot.py --check
docker compose up -d
docker compose logs --tail=50 bot
```

Look for the Discord connection and registration messages. Verify that `/leases` works as an administrator and send a test `/req` by DM. Decline the test request to verify delivery without creating a real allocation. After an update or configuration change, run `docker compose up -d --build`.

### If the bot keeps restarting with Forbidden

Run the following from your existing bot directory. This stops the restart loop while you check Discord. Expiry cleanup resumes on startup.

```sh
docker compose stop bot
git pull --ff-only origin main
docker compose build bot
docker compose run --rm bot python bot.py --check-discord
```

Check that the application ID shown belongs to your bot. The diagnostic reads server and command access and checks staff channel permissions. It never sends messages, registers commands or touches the lease database. If a server is inaccessible, verify its ID and open the printed Discord installation link as a server manager. Authorize the same application on both servers. If the staff channel check fails, review its private channel permissions and `LOG_CHANNEL_ID`. Keep your token and API key private.

Repeat the check and run `docker compose up -d` followed by `docker compose logs --tail=30 bot`. If command registration still fails, the bot reports which stage failed and the Discord error code.

### Start directly with Python

Alternatively, use Python 3.12 in the project directory.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python bot.py --check
python bot.py
```

Keep this process running, including after reboots. Choose one installation method and run one instance. Docker Compose uses a restart policy and a persistent named volume. The Python version writes data to `data/leases.sqlite3` in the working directory.

## Review a request

In a DM, a member runs `/req` with an optional message such as “I completed my invites. Can I get an IPv4 please?” The bot checks membership and posts a card in the staff channel. It shows the member ID, message, plan, spent invites and any active lease. A member can have one open request and can resend it after 24 hours. Old approval buttons stop working when the request is replaced or closed.

Choose **Assign IPv4**, **Add ports**, **Renew** or **Decline**. Check your invite tracker and enter the member’s **verified lifetime total, including previously spent invites**. The bot subtracts earlier purchases automatically. A member’s message alone never proves their count. Staff are trusted to enter accurate totals. The bot does not read any third-party tracker.

For example, a member with 4 verified invites gets exactly 20 ports. When their total reaches 5, one extra pair brings them to 22 ports. With 9 total invites, they can renew all 22 ports for another 28 days. Redeeming the same five invites twice is blocked. If the initial total is already 9, the first assignment still costs only 4. The remaining 5 can be used later.

The recipient receives a private DM with the IPv4, ports, expiry, dashboard link, node login details and install command. They run the command on their Linux VPS. Keep it private because it includes a node token. For an administrator assigning their own IP, the bot uses a private Discord response. A blocked DM normally stops a new assignment before the API call. If delivery fails after creation, use **Connect** in the gateway dashboard and send the private command to the correct recipient. Check `/leases` first to avoid duplicates.

## Server commands

The commands below work only on the configured IPv4 server. Members use `/req` and `/dashboard` in DMs only. The bot checks permissions again on button clicks and form submission.

| Command | Who can run it | Purpose |
| --- | --- | --- |
| `/staff member:@Alex allow:true` | Administrator | Grant review and assignment access. Use `false` to revoke. Set channel visibility separately. |
| `/deploy member:@Sam verified_invites:4` | Administrator or authorized reviewer | Buy the initial 20 ports. |
| `/addports member:@Sam verified_invites:5 pairs:1` | Administrator or authorized reviewer | Spend one invite per extra pair. |
| `/renew member:@Sam verified_invites:9` | Administrator or authorized reviewer | Spend four new invites before expiry. |
| `/leases` | Administrator or authorized reviewer | Check local assignments even during a gateway outage. Use `verify:true` to compare them with the live gateway, or `page` to see more records. |
| `/deleteip member:@Sam` | Administrator | End one member's active allocation early after a private confirmation. |
| `/release lease_id:… tunnel_closed:true` | Administrator | Return a held or unconfirmed group to the pool after verification. Cannot delete an active lease. |

Reviewers cannot approve their own assignments or grant access to other people. Direct commands use the same pricing and verification rules as the staff buttons. Approval records go to the staff channel without install commands or API keys.

## Remove a member's allocation early

1. On the IPv4 server, run `/deleteip member:@Sam`. Check the member, lease ID, ports and expiry in the private prompt. Only the administrator who opened it can press **Delete IPv4 allocation** within 60 seconds. Choose **Cancel** or let it expire to leave the lease unchanged.
2. On confirmation the bot rechecks admin access and matches the lease against the live node ID, name and full port set. A renewal, port change or ambiguous match cancels the operation. The gateway removes that node's forwarding rules, including extra ports, and revokes its token. The shared IPv4, main node and other leases remain in place. Spent invites stay on the member's record.
3. The bot logs the removal in the staff channel and sends the member a DM. The private result reports delivery failures. If the gateway goes offline during deletion, check `/leases verify:true` and the dashboard when it returns. Confirm `/deleteip` again if you still want to finish the removal. If the same node is already gone after a recorded attempt, the bot finishes the lease locally without another delete request.
4. The ports remain held until you verify the old tunnel has closed. Then use `/release lease_id:… tunnel_closed:true` with the lease ID from the result. The bot checks the gateway again before returning the ports to the pool.

## If a deployment times out

Use `/leases verify:true` before trying again. The bot checks node identity and assigned ports without changing anything. A visible gateway node can belong to a different customer or have been created outside Discord. Check the intended member and lease name. If the node exists and the member missed the DM, use **Connect** in the dashboard to deliver the setup command privately. For an unconfirmed lease, wait for reconciliation and check the gateway before releasing any reservation.

Run `docker compose exec -T bot python bot.py --check` to test a read using the running container's settings. Temporary connection failures and selected gateway errors get one automatic retry on reads. The HTTP client never automatically repeats a write. After a lost creation response, the bot looks for the existing node by name and ports.

## Ports and expiry

The first five groups match the dashboard example. Each subsequent group advances by one two-digit port, three three-digit ports, six four-digit ports and ten five-digit ports.

```text
11,111-113,1111-1116,11111-11120
12,114-116,1117-1122,11121-11130
13,117-119,1123-1128,11131-11140
14,120-122,1129-1134,11141-11150
15,123-125,1135-1140,11151-11160
16,126-128,1141-1146,11161-11170
```

The 89 possible groups start at 11 through 99. Their combined ranges are `11-99,111-377,1111-1644,11111-12000`. Add-ons use free ports from `20000-24999`. Ports 25570 and 25571 stay untouched. The bot checks visible nodes and skips groups with any overlap. Gateway reservations, exclusions and pool limits can reduce available capacity. Add-on changes use `POST /api/nodes/assign` on the existing node.

The expiry worker runs on startup and checks every minute. When the lease ends it verifies the saved node ID, name and ports, then calls `POST /api/nodes/delete` to remove the node, rules and token together. Extra ports end at the same time. If the bot or gateway is offline, cleanup waits until it can run. Failures retry. If you manually rename a managed node or edit its ports, the bot stops automatic deletion of the mismatched node. Inspect the logs and the gateway if a removal stays pending.

After deletion, verify the previous tunnel has closed, especially for older or offline agents. Then use `/release` to make those ports available again. The bot also checks that the node and ports are absent from the gateway. A timed-out create is reconciled by its unique name and port set. For a request that remains unconfirmed, verify the gateway before releasing the reservation.

**Keep the database.** It contains the lease schedule, staff grants, outstanding requests and invitation spending. Back it up with the bot stopped. Keep the same database when updating. Removing the Compose volume or deleting the database loses expiry tracking and invite history. Keep `.env`, database backups, API responses and setup commands out of Git.

## Offline tests

With dependencies installed, run `python -m unittest discover -s tests -v`. Tests use temporary SQLite databases, mocked Discord interactions and a loopback gateway. They do not contact your production API.
