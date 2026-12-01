# Cattle Auction on Coolify

Use [coolify.compose.yaml](coolify.compose.yaml) as a raw Docker Compose service.
The intended placement is Oracle, in a dedicated `cattle-auction` project and
`development` environment, on the server's `coolify` Docker destination.

The worker waits for manual CLI jobs. It exposes no ports and keeps media,
checkpoints, JSON results, and the optional SQLite database in a named volume
at `/data`. Keep the same Coolify service and volume when upgrading.

## Release and credentials

The defaults build tag `v2.0.0` at commit
`fb8b1d7a6a822b86255840888b19d9fd14314235`. The build checks the tag against
the expected commit and installs the frozen lockfile. The runtime image smoke
check imports OpenCV, SQLite and yt-dlp EJS, initializes RapidOCR, and verifies
ffmpeg, Deno and the CLI.

To upgrade, set both `CATTLE_AUCTION_RELEASE` and `CATTLE_AUCTION_REVISION` on
the service to the published tag and its full commit SHA before rebuilding.
Set `OPENAI_API_KEY` and `GROQ_API_KEY` as runtime secrets for the default run.
Set `OPENROUTER_API_KEY` if you use `--provider openrouter`. Keep secret values
in Coolify.

## Run on Oracle

Check the worker and available storage from its Coolify terminal:

```sh
python /app/main.py --help
test -w /data
df -h /data
```

Run every auction job through `/data/run-auctions` in the worker terminal.
Pass multiple video URLs to one invocation to process them in order. The
launcher takes the shared lock at `/data/.auction.lock` for the entire run.
A second invocation exits with status 75 while a job holds the lock.

```sh
/data/run-auctions 'FIRST_YOUTUBE_URL' 'SECOND_YOUTUBE_URL'
```

For a newly created `/data` volume, install the launcher once from the
deployment checkout on the Docker host. Set `CONTAINER` to the exact worker
container name.

```sh
docker exec -i "$CONTAINER" sh -c 'set -C; cat > /data/run-auctions && chmod 755 /data/run-auctions' < deploy/run-auctions.sh
```

Run any standalone YouTube diagnostics under the same lock. For example,
check format availability without downloading media or calling Groq or OpenAI.

```sh
flock -n -E 75 /data/.auction.lock python -m yt_dlp --no-remote-components --js-runtimes deno --list-formats 'YOUTUBE_URL'
```

Use a terminal session that stays open for a long job. If interrupted, run the
same command again to reuse compatible checkpoints. Results are written to
`/data/<video_id>/result_<video_id>.json`.

Select v2.1.0 or a later release to use SQLite history. Run the CLI with
`--sqlite-db /data/auction-history.sqlite3` to add results to the same database
across jobs. Confirm the flag appears in `python /app/main.py --help` after
upgrading. The `v2.0.0` default writes JSON and checkpoints.

The Compose health check covers the worker's local binaries and output mount.
YouTube downloads and provider access need their own checks on Oracle.
