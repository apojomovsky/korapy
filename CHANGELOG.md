# Changelog

All notable changes to this project are documented here. The format
follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Entries are generated from Conventional Commit subjects by
`scripts/changelog.py` (see `docs/26-changelog.md`): do not hand-edit
between the generated markers.

## [Unreleased]

### Highlights

No highlights recorded yet.

<!-- changelog:generated:start -->
### Added

- doctor: warn when no host budget is set and admission prices nothing ([#819](../../issues/819))
- api: needs-you list and verdict across projects ([#845](../../issues/845))
- api: merged activity feed and shipped list ([#849](../../issues/849))
- web: show per-project tracker mode in tickets lanes ([#852](../../issues/852))
- web: record 861 QA verdicts, pin lowercase freshness wording ([#861](../../issues/861))
- hub: operate the heartbeat between passes ([#865](../../issues/865))
- doctor: warn on a backed-up outbox before a variant flip ([#1046](../../issues/1046))
- lint: run ruff check with a measured rule set ([#1173](../../issues/1173))
- drive: release held low tickets when slots sit idle ([#1363](../../issues/1363))
- 1567: add GET /v1/timeline ticket progress steps with real times ([#1567](../../issues/1567))

#### github

- reset-wait retry for the GraphQL and board paths ([#739](../../issues/739))
- log board owner-resolution reads in gh-calls ([#838](../../issues/838))
- thread the caller tag through paced_run_with_reset_wait ([#839](../../issues/839))

### Fixed

- merge: degrade when the forge has no pending_checks ([#596](../../issues/596))
- eligibility: read over-qualified refs in the R3 lint ([#759](../../issues/759))
- freeze: narrow owned-pause delete, close fd on fdopen failure ([#779](../../issues/779))
- projects: review fixes for the fleet share verb ([#793](../../issues/793))
- paths: route host writers through ensure_dir with parent modes ([#820](../../issues/820))
- setup: exit 4 on a hold label colliding with a bootstrap label ([#824](../../issues/824))
- layering: allow hold the board and tracker reads its attention rows need ([#826](../../issues/826))
- hooks: run full suite on test assets, clarify pushed-refs comment ([#835](../../issues/835))
- hub: route unknown methods through the Host-checked 405 fallback ([#864](../../issues/864))
- hub: one heartbeat seam, clean --once interrupt ([#880](../../issues/880))
- test: reset cached retry bound before patched-budget tests ([#890](../../issues/890))
- holds: read prefixless rows through the repo maps ([#901](../../issues/901))
- git: add toolchain and cache steps to the CI mergiraf install ([#902](../../issues/902))
- git: name the attributes restore, drop the duplicated row, pin setup exits ([#922](../../issues/922))
- new: report an unreadable hold label instead of silently defaulting ([#964](../../issues/964))
- needsyou: resolve joins through short-to-tracker maps ([#970](../../issues/970))
- needsyou: read the drive limit skip codes through drivestate ([#988](../../issues/988))
- takeoff: resolve review HEAD through mergeup.resolve_commit ([#997](../../issues/997))
- dist: clean stale artifacts before uv build ([#1031](../../issues/1031))
- ci: tail the failing leg's log and keep a single launch module ([#1032](../../issues/1032))
- takeoff: read body prose through prose, not gh ([#1042](../../issues/1042))
- lane: warn on journal failure and trim old rows ([#1087](../../issues/1087))
- units: read only services after -- in the held-worktree guard ([#1103](../../issues/1103))
- lint: clear review lows on the star-import mirror, locked ruff and guide ([#1197](../../issues/1197))
- typecheck: mistyped token, port and repo stay fail-closed ([#1200](../../issues/1200))
- freeze: cover fdopen-failure cleanup, note empty-pause scope ([#1246](../../issues/1246))
- new: fail fast on deterministic hold-label read errors ([#1303](../../issues/1303))
- answer: build verb trackers on the agent share ([#1406](../../issues/1406))
- ticketlint: read body prose through prose, not gh ([#1475](../../issues/1475))
- make: pass the TUI build contexts as argv from the Makefile ([#1497](../../issues/1497))

#### api

- record the transport path rate limits in the budget cache ([#846](../../issues/846))
- close the 849 review lows on activity feed and shipped list ([#904](../../issues/904))
- pin the budget write failure and clarify the version 6 note ([#931](../../issues/931))

#### board

- drop orphan milestone due and flag without a title ([#774](../../issues/774))
- keep a backup this run did not write on VACUUM failure ([#821](../../issues/821))
- keep the winners backup on a reworded VACUUM conflict ([#968](../../issues/968))
- verify the kept backup on a code-only VACUUM conflict ([#1278](../../issues/1278))

#### cli

- why reads sessions through prompts and fails closed on journal errors ([#822](../../issues/822))
- close the 822 review lows on why exits and plan JSON ([#993](../../issues/993))
- label paths and hub export write in the verb manifest ([#1101](../../issues/1101))

#### dashboard

- keep ticket goldens and schema stamp after master merge ([#1089](../../issues/1089))
- bound the CPU watermark age to the stale window ([#1145](../../issues/1145))
- close the 1455 review lows on the watermark bound ([#1455](../../issues/1455))

#### docs

- state the fresh-starts-only daily start cap in the guide and dispatch loop ([#1054](../../issues/1054))
- pin commands.md flags and exit codes to the verb manifest ([#1137](../../issues/1137))
- qualify the guide lane paragraph as opt-in switch ([#1514](../../issues/1514))

#### doctor

- clamp negative hold window to the default ([#985](../../issues/985))
- read a zero hold window as the default ([#1000](../../issues/1000))
- read a non-finite hold window as the default ([#1282](../../issues/1282))
- read a NaN hold window as the default ([#1319](../../issues/1319))

#### drive

- list merged pulls for unclaimed tickets with a bounded older-of cutoff ([#688](../../issues/688))
- refuse per-project maps in reviewrecord pairs ([#770](../../issues/770))
- close the 776 review lows on plan start rows ([#776](../../issues/776))
- refuse a shared tracker repo with disagreeing operator lists ([#816](../../issues/816))
- keep the start journal and day count across a mid-pass crash ([#817](../../issues/817))
- hard pause kind reaches the dashboard, gate and resume recovery ([#833](../../issues/833))
- count the plan band down from the configured period ([#869](../../issues/869))
- spell the reviewer role through reviewrecord.REVIEWER_ROLE ([#884](../../issues/884))
- find reprompt sessions by their recorded unit ([#918](../../issues/918))
- read linked pull holds from the repository ([#919](../../issues/919))
- count only orphan releases in drive status ([#939](../../issues/939))
- cover the operator refusal paths and name same-project entries ([#953](../../issues/953))
- unify pass_end skip counts and close the pass on interrupt ([#954](../../issues/954))
- read no-signal success as unknown and drop the dead branch cache ([#1001](../../issues/1001))
- close review lows from #919 on pull-hold reads ([#1038](../../issues/1038))
- fail the drive-cap doctor row so the attention seam carries it ([#1043](../../issues/1043))
- mark repos with a refused feed or board read as unverified ([#1045](../../issues/1045))
- pin the verified reprompt leaf through resume ([#1072](../../issues/1072))
- warn on pre-reporter units and keep starvation across failures ([#1100](../../issues/1100))
- keep note-failure quiet on lock races with a live holder ([#1126](../../issues/1126))
- close review low from #770 on partial resolved maps ([#1233](../../issues/1233))
- qualify merged-pull listing bound past the hard maximum ([#1263](../../issues/1263))
- qualify listing claims with the hard maximum ([#1264](../../issues/1264))
- qualify the gate's merged-pull listing bound ([#1271](../../issues/1271))
- read a still-running default branch as running, never red ([#1306](../../issues/1306))
- close review lows from #1306 on running reads ([#1308](../../issues/1308))
- drop the dead import re left by the grammar move ([#1335](../../issues/1335))
- a transient refusal never holds a ticket for a human ([#1417](../../issues/1417))
- keep backfill setting keys as subscript reads ([#1435](../../issues/1435))
- close round-2 review lows on failed-worker resumes ([#1467](../../issues/1467))
- one resolver for the backfill settings ([#1470](../../issues/1470))
- the backfill counts proceeding rows against free slots instead of standing down for any of them ([#1478](../../issues/1478))
- one snapshot for the backfill settings resolver ([#1489](../../issues/1489))
- resolve the low class through one resolver only ([#1551](../../issues/1551))
- name the backfill room net of earlier releases per ticket Refs #1499.

#### github

- harden the read cache review findings ([#738](../../issues/738))
- floor take debt, mirror parents check, cover spent budget ([#760](../../issues/760))
- close the 781 review lows on pacer spend isolation ([#781](../../issues/781))
- cover the coordinator role in the gh shim allow list ([#803](../../issues/803))
- re-read stored fork flags live so a guessed external heals ([#818](../../issues/818))
- review lows on the five script verbs ([#830](../../issues/830))
- log data-less graphql bodies as failures, cover log branches ([#859](../../issues/859))
- run the gh token fetch past the agent shim ([#872](../../issues/872))
- cost gh writes behind leading globals and repo archive/rename ([#873](../../issues/873))
- condition etags on exact URLs, nest flags, print revalidated ([#895](../../issues/895))
- keep the reported reset in TrackerRateLimited.retry_after past give-up ([#910](../../issues/910))
- route operator verbs to the agent share and pin the 806 review lows ([#936](../../issues/936))
- draw the merge-gate review read on the agent share ([#949](../../issues/949))
- tag pull-label, setup and sweep reads with their own callers ([#961](../../issues/961))
- thread the caller tag through the board two-alias read ([#962](../../issues/962))
- board-mode per-item REST reads bypass pacing, the per-pass cap, and the call log ([#1044](../../issues/1044))
- forward run keywords through the drive pass runners ([#1108](../../issues/1108))
- rotate starved order, count labels reads, cache refill rate ([#1142](../../issues/1142))
- log the gh token fetch past the agent shim ([#1157](../../issues/1157))
- size the pacer bucket to a full pass and hold the cursor on a cut-short resync ([#1210](../../issues/1210))
- route setup and launch re-reads to the agent share ([#1252](../../issues/1252))
- surface agent pacer waits and count the pass budget once ([#1301](../../issues/1301))
- mirror the merge parent check in the verbs fake ([#1312](../../issues/1312))
- gate pacer-wait marker on agent class, pin graphql passthrough ([#1416](../../issues/1416))
- log the token-fetch resolution failure past the shim ([#1434](../../issues/1434))

#### hygiene

- unify tree-wide relative clone-path resolution ([#665](../../issues/665))
- plan no image candidates when the listing is unreadable ([#1102](../../issues/1102))
- fail closed on bare tag lines and pin the tag form ([#1139](../../issues/1139))
- re-resolve live tags, share the inside check, surface skip notes ([#1149](../../issues/1149))
- fail closed on whitespace tag lines ([#1163](../../issues/1163))
- transient worktree notes skip usage refusal, split EROFS reason, skip symlinks in root-owned audit ([#1353](../../issues/1353))
- keep non-ticket worktrees when live units unreadable ([#1360](../../issues/1360))

#### launch

- fail a flagged resume that carries extras onto another runtime ([#458](../../issues/458))
- close held-worktree guard gaps from review ([#1050](../../issues/1050))
- close held-worktree review lows from #1050 ([#1073](../../issues/1073))
- close review lows from #884 on reviewer-role spelling ([#1245](../../issues/1245))

#### policies

- close main-loop fail-open on board.ready with pre-seeded quotas ([#885](../../issues/885))
- close main-loop fail-open on board.ready with pre-seeded quotas ([#1220](../../issues/1220))
- close main-loop fail-open on board.ready with pre-seed ([#1221](../../issues/1221))

#### pressure

- share the resources load-per-CPU resolver ([#747](../../issues/747))
- reject non-finite MemAvailable as unknown ([#1107](../../issues/1107))
- share the resources load-per-CPU resolver ([#1114](../../issues/1114))
- share the resources load-per-CPU resolver ([#1471](../../issues/1471))

#### release

- address round-3 review findings on the changelog generator ([#907](../../issues/907))
- close round-5 review gaps on exit codes, fetch, and dist hermeticity ([#908](../../issues/908))
- date-stable table check, exit 3 on gh failure, bare-low retriage ([#909](../../issues/909))
- close 1012 review lows on branch and version parsing branch_ok refuses rev-parse failure; versions validated strictly ([#1012](../../issues/1012))
- unwind the half-applied tree on apply failure ([#1020](../../issues/1020))
- warn naming milestones with no scope entry ([#1021](../../issues/1021))
- exit 4 with one line when table markers are missing ([#1026](../../issues/1026))
- fail the table check on milestones with no scope entry ([#1030](../../issues/1030))
- close 1505 review lows on the unwind paths Cover the write-failure restore, join both restore details, soften tag unwind. ([#1505](../../issues/1505))
- close 1021 review lows on unknown scope titles skip blank titles, dedupe repeats with a set ([#1506](../../issues/1506))
- fold regen commits into their ticket ([#1510](../../issues/1510))

#### resources

- share one MemTotal MB resolver with heavy ([#783](../../issues/783))
- exempt borrowed idle share from slice drift ([#1051](../../issues/1051))
- close review lows from #1051 on slice drift ([#1096](../../issues/1096))
- reject non-finite MemTotal as unknown ([#1148](../../issues/1148))

#### sync

- harden board poll snapshot fallback and gating docs ([#782](../../issues/782))
- keep the rolling audit out of the exit and make its batch a setting ([#809](../../issues/809))
- pin three schema-cache edges from review ([#947](../../issues/947))
- close the 809 review lows on audit and paging ([#979](../../issues/979))
- close the 980 review lows on re-walk cost and audit ([#980](../../issues/980))
- close review lows on snapshot fallback and gating docs ([#1150](../../issues/1150))

#### tickets

- pin pulls_index agreement, show mixed refs, document merged-today ([#921](../../issues/921))
- clear round-5 lint findings on missing, markers and the doctor filter ([#1143](../../issues/1143))
- clear round-5 review lows on acceptance, quota and milestone ([#1170](../../issues/1170))

#### tui

- keep the schema warning across a failed poll ([#1174](../../issues/1174))
- keep gp quiet until Peek draws and prove agent rows fit ([#1175](../../issues/1175))
- size the overflow peek from the leftover rows ([#1176](../../issues/1176))
- keep the data-problem stem in the header only ([#1177](../../issues/1177))
- close the round-2 UI review findings on theme purity and candidates ([#1178](../../issues/1178))
- pin the version proof, literal version test and atomic export ([#1179](../../issues/1179))
- prove plain API-major refusal and name TUI flags ([#1227](../../issues/1227))
- pin README version line and rename-failure exit ([#1270](../../issues/1270))
- drop dead detect_theme, pin resolve_theme over detect_auto ([#1331](../../issues/1331))
- close 1336 review lows on zero tick and dim helper ([#1336](../../issues/1336))
- skip blank verdict chips on the chip row ([#1337](../../issues/1337))
- document the image test stage in the tui-check gate docs ([#1338](../../issues/1338))
- mark hidden list rows and store short peek screens ([#1340](../../issues/1340))
- take the terminal in TerminalGuard take ([#1343](../../issues/1343))
- exit 128 plus signal after restoring the terminal ([#1344](../../issues/1344))
- harden the cold outage smoke tests and pin cold screens ([#1350](../../issues/1350))
- drop the image target cache so trees never share artifacts ([#1351](../../issues/1351))
- pin the image-prune capture source ([#1354](../../issues/1354))
- show and yank the server-sent ticket URL on the detail view ([#1397](../../issues/1397))
- whole-string width math for emoji and capped bottom labels ([#1403](../../issues/1403))
- close the round-4 UI review blockers on the ruled-ledger Home ([#1404](../../issues/1404))
- truncate on grapheme cluster boundaries ([#1422](../../issues/1422))
- bare-edge frame for empty header and body rows ([#1423](../../issues/1423))
- reword the non-ticket answer test comment ([#1436](../../issues/1436))
- unverified copy words that fit 80 columns ([#1521](../../issues/1521))
- stamp the saved copy with the data age, not the clock ([#1522](../../issues/1522))
- keep the scrub test free of literal home paths ([#1550](../../issues/1550))
- derive colour-gated marks from the stored palette ([#1552](../../issues/1552))

#### web

- validate doctor statuses and harden peek window ([#771](../../issues/771))
- sync shipped next copies with the ui-redesign originals ([#843](../../issues/843))
- track the merged snapshot schema ([#844](../../issues/844))
- share one agent classifier and quiet bound across next views ([#850](../../issues/850))
- agent pane review findings on focus return, tap targets and durations ([#851](../../issues/851))
- limits review findings on held errors and stale wording ([#853](../../issues/853))
- retry failed log loads on poll, count filtered matches ([#854](../../issues/854))
- wire palette combobox and recapture theme screenshots ([#855](../../issues/855))
- restore the token prompt the switch dropped ([#856](../../issues/856))
- name stale data in the next-shell 401 banner ([#900](../../issues/900))
- close the 913 review lows on UTC clock, agent nav and style guard ([#913](../../issues/913))
- forbid defer/async on the next theme script ([#933](../../issues/933))
- close review lows on next storage keys and the ui route count ([#996](../../issues/996))
- close the 1036 review low on storage call-site methods ([#1036](../../issues/1036))
- close 1062 review lows on log 401 retry and filtered count ([#1062](../../issues/1062))
- shrink limits filter and pin tick and chip agreement ([#1070](../../issues/1070))
- close 1076 review lows on home wording, stamp guard and bundle ([#1076](../../issues/1076))
- close 1077 review lows on home titles, idle ages and ended link ([#1077](../../issues/1077))
- close the 1086 review lows on agent nouns, timeline race and stage overflow ([#1086](../../issues/1086))
- pin home sections to the view sections ([#1097](../../issues/1097))
- close the 1124 review lows on palette ring, phone help and sheet shot ([#1124](../../issues/1124))
- clear the stale memory token and back off failing polls ([#1138](../../issues/1138))
- harden the 401 banner test against swapped branches ([#1269](../../issues/1269))
- draw the palette focus ring inset to survive dialog clipping ([#1468](../../issues/1468))
- drop the dead POLL_MS import the backoff rework left ([#1469](../../issues/1469))
- close the 1487 review lows on timeline comment and harness pointer ([#1487](../../issues/1487))
- match defer/async case-insensitively on next theme script ([#1539](../../issues/1539))
- close the 1487 review lows on timeline comment and harness pointer ([#1710](../../issues/1710))

#### why

- return no review on a non-plain repo name ([#1002](../../issues/1002))
- close round-1 review findings on setup reads and stamp shape ([#1129](../../issues/1129))
- gate the plan row on the default-branch status like --plan ([#1267](../../issues/1267))
- pin the forge-error store close on the shared settings read ([#1373](../../issues/1373))
- close review lows on the plan-gate wording and forge setup ([#1388](../../issues/1388))

### Security

#### serve

- count shipped rounds through reviewrecord.all_records ([#892](../../issues/892))
- close review round 2 on needs-you urls and option blocks ([#1402](../../issues/1402))
- ignore repeated option numbers with a report ([#1426](../../issues/1426))
- stamp the rebuild error on 304s, harden doctor numbers, round TUI read time up ([#1495](../../issues/1495))
- address round-2 review on agents schema-13 fields ([#1542](../../issues/1542))
- keep quiet groups when capping ended run history ([#1546](../../issues/1546))
- distinguish timeline failures and resolve repos outside checkouts ([#1584](../../issues/1584))
- resolve timeline, tail and peek repos by either spelling ([#1598](../../issues/1598))

### Changed

- drive: drop dead aliases, public git seam, hub docstring ([#878](../../issues/878))
- drive: canonicalize the origin-lookup seam on syncli.git ([#1214](../../issues/1214))

### Documentation

- 645: drop premature follow-up issue number from docs/17 ([#645](../../issues/645))
- tests: recount survey modules, re-source shape rows in docs/21 ([#772](../../issues/772))
- 792: address round-2 review findings on the notifier design ([#792](../../issues/792))
- onboarding: fix round-2 review findings in getting started design ([#794](../../issues/794))
- 795: match focus path-startable to the gate on cross-repo refs ([#795](../../issues/795))
- 813: honest status lines and the real project contract ([#813](../../issues/813))
- quote the branch-green counter in the quickstart summaries ([#827](../../issues/827))
- architecture: file AR-7 and AR-17 jointly under #807 ([#834](../../issues/834))
- loop: resolve review lows on docs/22 ([#860](../../issues/860))
- usage: resolve review lows on doc 23 ([#866](../../issues/866))
- 27: close the review lows from #840 ([#875](../../issues/875))
- tui: sync dashboard schema version to 6 ([#886](../../issues/886))
- onboarding: add stop row to getting-started stage table ([#923](../../issues/923))
- 990: address review lows on the notifier design ([#990](../../issues/990))
- 992: close review lows from #795 on focus design doc ([#992](../../issues/992))
- 31: fix round-4 review findings on trust design ([#1029](../../issues/1029))
- 1033: renumber focus doc to 32 to free duplicate 26 ([#1033](../../issues/1033))
- 1035: scope remote-tip resolver claim to drive.py in docs/17 ([#1035](../../issues/1035))
- 1037: close review lows from #795 on focus design doc ([#1037](../../issues/1037))
- 1040: close review lows from #795 on focus cross-repo startability ([#1040](../../issues/1040))
- guide: state the fresh-starts-only day-cap rule ([#1059](../../issues/1059))
- architecture: keep the #739 pointer in AR-17 evidence ([#1166](../../issues/1166))
- 21: recount totals after master merge ([#1217](../../issues/1217))
- 27: record the T14/T15 renumber in dependency order ([#1491](../../issues/1491))
- 1526: close review lows from #992 on focus design doc ([#1526](../../issues/1526))
- 1035: scope remote-tip resolver claim to drive.py in docs/17 ([#1573](../../issues/1573))
- guide: close review lows from #1133 on the load-gate wording Refs #1462.

#### 09

- conditional unset-budget doctor warning after 819 ([#937](../../issues/937))
- name the zero-project case in the unset-budget warning ([#1055](../../issues/1055))
- close review lows from #1055 on the unset-budget ok case Refs #1484

#### 17

- pin the post-resume tip-move test to its fake run ([#653](../../issues/653))
- retitle section 7 tickets as filed ([#1009](../../issues/1009))
- name the filed takeoff-HEAD follow-up as #997 ([#1039](../../issues/1039))
- scope section 7 title to the evidenced filed ticket ([#1730](../../issues/1730))

#### 20

- name constants.rs for the built-for pair ([#754](../../issues/754))
- revise the TUI design to the current tree and the reviewed interface ([#1180](../../issues/1180))
- fix review lows on served agent fields and stage words ([#1196](../../issues/1196))

#### 28

- fix round-6 review findings on touch sets, unwind replay, stubbed check ([#903](../../issues/903))
- fix review lows on conflict-free flow ([#927](../../issues/927))
- fix review lows on conflict-free flow ([#1024](../../issues/1024))
- fix round-4 review lows on conflict-free flow ([#1028](../../issues/1028))
- fix round-6 review findings on replay scope and merge guard ([#1041](../../issues/1041))
- scope the integrator stash pops to stashed paths ([#1496](../../issues/1496))

#### 29

- wake the coordinator with a budgeted periodic check ([#905](../../issues/905))
- address review findings on invariants and self-healing ([#1362](../../issues/1362))
- cite the doc-24 per-key interval floor in section 3 ([#1392](../../issues/1392))

#### commands

- name the drive crash-path exit code 4 ([#940](../../issues/940))
- name the korapy-tui flags and exit codes ([#1254](../../issues/1254))
- name the plain lane name rule on the lane row Refs #1133.

#### github

- fold the acquire-raise note into docs/19 ([#733](../../issues/733))
- small GitHub-accounting cleanups ([#1047](../../issues/1047))
- fix empty check-runs page wording to defer to status ([#1121](../../issues/1121))
- five low notes on the GitHub-calls design (docs/19) ([#1202](../../issues/1202))
- name the acquire-raise fallback when no reset was read ([#1208](../../issues/1208))

#### web

- resolve 857 review lows in redesign spec ([#857](../../issues/857))
- use absolute theme script path in ui-redesign headers ([#894](../../issues/894))
- cite the alias-removal follow-up in the redesign spec Refs #1251.

- 70 test, build, chore and ci commits.
<!-- changelog:generated:end -->

## [0.1.0] - 2026-11-30

### Highlights

The 0.1.0 baseline covers the fleet core from its first commit: the dispatch loop claims ready tickets and launches one agent per ticket in its own worktree under a shared host budget, with quota-aware model chains and paced GitHub calls behind tracker and forge interfaces. Review records, takeoff gates and a serialized merger land each ticket, while the board store, journal and coordinator logbook keep every card in step with its issue. Operators watch the fleet through the read-only dashboard and snapshots, shape load with profiles, the heavy lane and disk pressure plans, and pause the world safely with freeze. Agent ergonomics, area locks, the leak guard and multi-host claims through the hub round out the loop.

<!-- changelog:baseline: 2ab12b50e2c05c9e0f406998b7de90ee0b8bd6d6 -->
<details>
<summary>Full generated list (339 entries from 374 commits, through 2ab12b5)</summary>

### Added

- port the git and prose helpers ([#3](../../issues/3))
- one resolver per corral directory, and atomic writes ([#5](../../issues/5))
- port the gh runner, its error classes and the GraphQL pacer ([#8](../../issues/8))
- port the coordinator lease, journal and events, keyed by project ([#10](../../issues/10))
- the layered settings resolver and config show ([#11](../../issues/11))
- review records and merge-up inheritance ([#17](../../issues/17))
- the runtime-neutral agent registry ([#18](../../issues/18))
- the omp and opencode runtime adapters ([#25](../../issues/25))
- one worktree per ticket ([#27](../../issues/27))
- transient agent units, one host-wide spawn lock ([#28](../../issues/28))
- the paced gh shim for agent calls ([#30](../../issues/30))
- the hold predicate every resume path checks ([#32](../../issues/32))
- launch, resume, tail and stop ([#33](../../issues/33))
- the quota ledger and reactive marks ([#41](../../issues/41))
- provider states and the quota gate ([#42](../../issues/42))
- the accounts file and the reader protocol ([#44](../../issues/44))
- admission, a pure decision over total cap, floors and ceilings ([#45](../../issues/45))
- model declarations and the per-launch overlay ([#47](../../issues/47))
- corral quota verbs and the launch gate ([#48](../../issues/48))
- corral gc, a plan-only hygiene audit with proof before removal ([#49](../../issues/49))
- corral snapshot, one read-only view of the host ([#52](../../issues/52))
- the forge interface, its GitHub adapter, and a forge-sourced review base ([#54](../../issues/54))
- corral doctor, a read-only health report ([#56](../../issues/56))
- the host project registry, and launch admission through corral.admission ([#58](../../issues/58))
- corral init, detection and corral.toml for the inline layout ([#61](../../issues/61))
- the board store, a local SQLite cache with claims as transactions ([#63](../../issues/63))
- the tracker interface, its GitHub adapter, and sync into the board store ([#65](../../issues/65))
- corral init writes hooks, the overlay and the host registration; corral uninit ([#67](../../issues/67))
- the mirror pass, the outbox written back to the tracker ([#69](../../issues/69))
- corral init --ops, the split layout ([#71](../../issues/71))
- built-in role prompts, overrides, and corral launch --role ([#72](../../issues/72))
- corral disk, pressure, a reclaim plan, and the launch gate ([#77](../../issues/77))
- the leak guard and corral leakcheck ([#78](../../issues/78))
- rebuild claims from the tracker on a full resync ([#80](../../issues/80))
- corral takeoff, the project-level gate before a PR ([#83](../../issues/83))
- init: suggest a test command when none is detected ([#88](../../issues/88))
- deps: pin the muse runtime to major 1 ([#97](../../issues/97))
- muse: render the json stream in tail ([#119](../../issues/119))
- tracker: the decision write seam, comment and add_label ([#122](../../issues/122))
- settings: board settings and validation ([#148](../../issues/148))
- muse: render tool.result in tail and settle verified items ([#152](../../issues/152))
- accounts: declare where quota readers live ([#158](../../issues/158))
- doctor: the board check and migration path ([#162](../../issues/162))
- launch: the reviewer role reaches the runtime ([#171](../../issues/171))
- add the pure host resource budget core ([#226](../../issues/226))
- budget: make the reviewer time budget configurable per project ([#280](../../issues/280))
- policies: add a generic ready-made eligibility policy ([#353](../../issues/353))
- coord: add the events list verb ([#379](../../issues/379))
- coord: add events --follow with per-row flush ([#400](../../issues/400))
- forge: add the merge seam with pinned head and post-merge verify ([#402](../../issues/402))
- repo: korapy repo rename migrates the store keys after a GitHub rename ([#491](../../issues/491))
- quota: the drive pass refreshes stale readings and shows their age ([#558](../../issues/558))
- checks: parallel interpreter legs and a reusable green-matrix proof ([#557](../../issues/557))
- launch: push over HTTPS through gh when the SSH agent is unusable ([#583](../../issues/583))
- push: the pre-push hook recognizes a fresh green-matrix proof ([#601](../../issues/601))
- decision: korapy decision record ([#695](../../issues/695))
- loop: a research ticket kind that finishes as a Findings comment ([#693](../../issues/693))
- agents: configurable per-agent wall-clock limit ([#694](../../issues/694))
- freeze: hold dispatch with drain and merge-gated resume ([#696](../../issues/696))
- settings: one tracker-repo resolver ([#712](../../issues/712))
- github: log the drive's own GitHub calls and the real pass duration ([#804](../../issues/804))
- api: agent rows always carry model, role and title ([#847](../../issues/847))
- api: attribute holds projects through the repo maps ([#848](../../issues/848))

#### board

- carry board concepts through the store and inject the graphql seam ([#145](../../issues/145))
- the graphql board reader ([#154](../../issues/154))
- the board sync step ([#159](../../issues/159))
- board mirror writes ([#167](../../issues/167))
- one tracker factory for sync, mirror, drive and doctor ([#176](../../issues/176))
- add the standard board types and the pure planner ([#355](../../issues/355))
- add the board mapping writer ([#361](../../issues/361))
- add the GitHub board provisioner and its factory ([#397](../../issues/397))
- github setup provisions boards, writes the mapping and populates ([#407](../../issues/407))
- add the board doctor rows ([#411](../../issues/411))
- new --create-remote provisions the board and writes the mapping ([#427](../../issues/427))
- the board step adds every missing issue each pass ([#566](../../issues/566))
- korapy keeps a card's Status in step with its issue ([#585](../../issues/585))
- a drift row in doctor, a sweep verb and the standing board rule ([#604](../../issues/604))

#### drive

- the dispatch skeleton, lock and plan pass ([#118](../../issues/118))
- the gate order for dispatch candidates ([#151](../../issues/151))
- claim candidates and hand starts to launch ([#161](../../issues/161))
- recover orphan claims ([#166](../../issues/166))
- journal, snapshot section, pause file and day cap ([#170](../../issues/170))
- stuck detection, restart budget and give-up ([#173](../../issues/173))
- ship the user timer unit and drive doctor checks ([#188](../../issues/188))
- schedule reviewers and fix rounds ([#203](../../issues/203))
- resume a recordless reviewer once to leave a record ([#706](../../issues/706))

#### eligibility

- the project eligibility hook ([#124](../../issues/124))
- carry board concepts into ticket rows ([#165](../../issues/165))
- a project's own policy module imports from its ops root ([#593](../../issues/593))
- area locks, gate-held and released at merge ([#714](../../issues/714))
- optional milestone-first ordering ([#718](../../issues/718))
- honour Depends-on lines in ticket bodies and the needs-hardware label ([#763](../../issues/763))

#### heavy

- pressure-aware lane admission and doctor rows ([#493](../../issues/493))
- bypass, reserved roles and the journal surface ([#506](../../issues/506))
- weighted slots with limits, replacing the takeoff suite lock ([#460](../../issues/460))
- the lane queue, waiters, status and plan ([#470](../../issues/470))
- fair order, bounded backfill and reaping for the lane queue ([#483](../../issues/483))
- the estimator, the ledger readers and the rollup verb ([#486](../../issues/486))

#### hub

- add the hub skeleton, host registry and claims table ([#256](../../issues/256))
- add lease renewal, release and stale-holder recovery ([#259](../../issues/259))
- add export, import, backup, version check and doctor rows ([#269](../../issues/269))
- push snapshots with the heartbeat and serve the aggregated dashboard ([#275](../../issues/275))
- add the operator verbs remove-host, release and rotate-token ([#297](../../issues/297))
- compose the hub claim with the drive loop ([#305](../../issues/305))
- take off the hub series and release orphan grants ([#310](../../issues/310))

#### hygiene

- config and validation for hygiene rules ([#649](../../issues/649))
- directory planning for age, count and size selectors ([#655](../../issues/655))
- session planning over the disk.py proof ([#662](../../issues/662))

#### merge

- add korapy merge, the serialized verified squash-merge verb ([#449](../../issues/449))
- a per-project merge method (squash or merge commit) ([#464](../../issues/464))
- a pending check is not a failure; add --wait ([#599](../../issues/599))
- agentic merge by default when every criterion passes ([#717](../../issues/717))

#### new

- scaffold a local project with corral new ([#262](../../issues/262))
- onboard a new project through the init writer ([#271](../../issues/271))
- create the remote through the forge interface ([#282](../../issues/282))
- bootstrap labels with github setup ([#290](../../issues/290))
- add template-dir and the repository doctor rows ([#301](../../issues/301))

#### profiles

- add declarations, validation and adapter option schemas ([#258](../../issues/258))
- add the selections file and the six-layer resolver ([#266](../../issues/266))
- assign a profile to a ticket by label, board field or pin ([#272](../../issues/272))
- add temporary overrides and the session profile record ([#274](../../issues/274))
- wire profile selection into launch and resume ([#284](../../issues/284))
- add the operator verbs, doctor rows and snapshot field ([#288](../../issues/288))
- add adapter option schemas and runtime setup checks ([#295](../../issues/295))
- cut over to profiles and reject the old models and runtime keys ([#441](../../issues/441))

#### resources

- add the resources settings surface ([#261](../../issues/261))
- add the host ledger and guard ([#268](../../issues/268))
- wire the host budget into the launch path ([#278](../../issues/278))
- add the resources doctor rows ([#286](../../issues/286))
- add foreign claims and pressure backoff ([#292](../../issues/292))
- add the resources snapshot and the capacity report ([#304](../../issues/304))

#### runtimes

- the muse adapter argv and registration ([#100](../../issues/100))
- muse per-launch config and one-line config errors ([#104](../../issues/104))
- muse sessions and resume through the recorded id ([#112](../../issues/112))
- classify muse usage errors, default unknown ([#115](../../issues/115))
- remove opencode support ([#357](../../issues/357))

#### serve

- add the S1 routes and the snapshot endpoint ([#264](../../issues/264))
- add the serve settings, bind rules and verb ([#277](../../issues/277))
- add the filtered views with limits and clamps ([#285](../../issues/285))
- cache snapshots and answer conditional requests ([#291](../../issues/291))
- add events, the journal and the event stream ([#293](../../issues/293))
- take off the dashboard API with validated query parameters ([#303](../../issues/303))
- add the projects route ([#329](../../issues/329))
- fixed default port with clickable startup URL ([#535](../../issues/535))

#### takeoff

- one full suite per host lock ([#157](../../issues/157))
- add --skip NAME with recorded skips ([#380](../../issues/380))
- add --plan to resolve the checks without running them ([#396](../../issues/396))

#### web

- serve the dashboard shell with token entry and a resilient poll loop ([#331](../../issues/331))
- add the overview and a poll loop that cannot die ([#333](../../issues/333))
- add the agent detail view and the tail pane ([#336](../../issues/336))
- add the log view with events and the journal ([#337](../../issues/337))
- add the board view and the body=0 board parameter ([#340](../../issues/340))
- polish the host-mode views from the W3 W5 and W6 reviews ([#356](../../issues/356))
- a readable dashboard with plain labels and a card grid ([#550](../../issues/550))
- dashboard polish, wider grid, lighter text, stale badge ([#571](../../issues/571))
- rework the dashboard around real gauges and a clearer layout ([#658](../../issues/658))
- polish dashboard gauges, pills and durations ([#663](../../issues/663))
- dashboard data panels for agents, attention, plan and quota ([#668](../../issues/668))
- add the doctor attention row and the agent peek pane ([#669](../../issues/669))
- dashboard polish 2, card heights and plan band wording ([#678](../../issues/678))

### Fixed

- expose the directory resolvers as corral paths ([#13](../../issues/13))
- one resolver for the default base ref ([#19](../../issues/19))
- keep the budget CLI tests quiet ([#26](../../issues/26))
- corral resume refuses a held ticket ([#75](../../issues/75))
- one resolver for which repo entry covers a clone ([#84](../../issues/84))
- sessions: keep reviewer launches out of the worker session ([#180](../../issues/180))
- registry: adapter runtime names and separator-terminated prefixes ([#184](../../issues/184))
- sessions: unify leaf resolvers and snapshot stop listings once ([#186](../../issues/186))
- settings: harden board settings and pin the variant typo case ([#193](../../issues/193))
- registry: terminate the init prefix and align coord runtime names ([#200](../../issues/200))
- hub: close unread-body connections, exchange versions on every call and harden the bind warning ([#328](../../issues/328))
- harden the coordinator, init, eligibility and the drive scans ([#330](../../issues/330))
- close the remaining review follow-ups across serve, doctor and resources ([#335](../../issues/335))
- policies: request in-flight tickets so live claims are not released ([#392](../../issues/392))
- new: report a label-create 422 as refused, not unreachable ([#403](../../issues/403))
- store: drop a pull request's claim and queued writes with its row ([#431](../../issues/431))
- profiles: let a declared default profile replace the built-in default ([#457](../../issues/457))
- repo: rename doctor sentence direction and one tracker-key join ([#502](../../issues/502))
- profiles: four follow-ups to the declared-default fix ([#472](../../issues/472))
- review: key review records by one repo spelling ([#499](../../issues/499))
- repo: sync and mirror honour the drive lock during a rename ([#497](../../issues/497))
- web: a non-finite finished count reads as zero ([#591](../../issues/591))
- snapshot: the human view guards the finished count too ([#607](../../issues/607))
- doctor: the zero-share slice row tells the truth about reconciling ([#630](../../issues/630))
- doctor: host-plus-zero-share drift names the hand stop ([#637](../../issues/637))
- quota: refresh quota at half the stale bound from pass start ([#644](../../issues/644))
- test: accept the README title in any case ([#692](../../issues/692))
- test: the decision holder-fallback tests ignore the agent id ([#703](../../issues/703))
- web: label running-for meta on narrow screens ([#744](../../issues/744))
- freeze: close two narrow race windows ([#748](../../issues/748))
- freeze: plain pause mode and no orphan on write failure ([#755](../../issues/755))
- muse: resume without model uses the recorded model ([#788](../../issues/788))
- hub: keep beat refusals that name no live other holder ([#808](../../issues/808))
- policies: close round-1 review gaps in board.ready opt-in ([#811](../../issues/811))
- hooks: address round-1 review findings on fast hooks ([#828](../../issues/828))

#### board

- harden field carriage, pacer guard and sync error lines ([#253](../../issues/253))
- a user-owned board resolves despite the organization NOT_FOUND ([#538](../../issues/538))
- the provisioner's items query no longer shadows the reader's ([#551](../../issues/551))
- skip field values of unmapped kinds instead of failing the read ([#560](../../issues/560))
- clear milestone due and closed flag with its title ([#728](../../issues/728))

#### coord

- render missing event row keys as empty fields ([#401](../../issues/401))
- reference the decision label constant and harden the docstring test ([#404](../../issues/404))
- key empty-id follow rows by content ([#406](../../issues/406))

#### drive

- wrap sqlite errors at claim time and hash the hostname in agent ids ([#178](../../issues/178))
- fail one stuck row closed on a raw sqlite refresh error ([#183](../../issues/183))
- count stuck restarts against the day cap ([#207](../../issues/207))
- harden the stuck sweep, reviewer claims and fail-safe branches ([#260](../../issues/260))
- harden the timer, plan parity and shared vocabulary ([#270](../../issues/270))
- read the hub settings through the settings object ([#341](../../issues/341))
- short opaque agent ids, a 422 is a rejection, release refused claims ([#359](../../issues/359))
- re-check eligibility before a restart and honor corral stop ([#373](../../issues/373))
- keep a finished claim when one release fails ([#409](../../issues/409))
- align the plan pass with the real pass and guard give_up ([#421](../../issues/421))
- resolve a claim's registry entry by ticket so finished workers are not restarted ([#425](../../issues/425))
- join a registry entry to its claim through the tracker repo ([#432](../../issues/432))
- one repo map per pass and a stricter resolver guard ([#454](../../issues/454))
- resolve a shared short repo name per project ([#456](../../issues/456))
- linked pulls from the tracker, one fix threshold constant ([#544](../../issues/544))
- one repo map resolution per claiming pass, tested exit 4 ([#528](../../issues/528))
- lows do not open a fix round, an open pull request is not startable ([#466](../../issues/466))
- the missing-review log agrees with the gate ([#507](../../issues/507))
- a reviewer without a recorded review starts nothing ([#487](../../issues/487))
- the stop path resolves its repo spelling through one resolver ([#508](../../issues/508))
- one length-safe read of the finished agent, held-row doc wording ([#517](../../issues/517))
- unreadable linked pulls refuse every kind and name the cause ([#555](../../issues/555))
- a project's pass only considers its own repositories ([#562](../../issues/562))
- one pulls listing per repository per pass, capped ([#575](../../issues/575))
- a pass not told which repositories it drives starts nothing ([#565](../../issues/565))
- the pulls check covers a takeover of a live-claimed ticket ([#578](../../issues/578))
- the eligibility policy loads once per pass ([#620](../../issues/620))
- no review-record lookups for rows outside the project's repositories ([#602](../../issues/602))
- read finished entries through the helpers in reviewed claims ([#634](../../issues/634))
- the missing-review log skips rows outside driven repos ([#638](../../issues/638))
- withdraw tickets whose pull request already merged ([#699](../../issues/699))
- the review-record resume lows ([#716](../../issues/716))
- milestone-first lows (host-full reason, shared key, state validation, tests, stale flag) ([#729](../../issues/729))
- drop synthetic area holder on released claim and resolve area settings once ([#746](../../issues/746))
- keep open-pull rows requested so finished workers hand over to reviewers ([#761](../../issues/761))
- never fresh-start a board card the Status shows in review ([#789](../../issues/789))
- review findings on the honest timer pass ([#807](../../issues/807))

#### github

- report a label-create 422 as refused, not unreachable ([#399](../../issues/399))
- send resolved project and repo ids to board mutations ([#742](../../issues/742))
- isolate pacer spend per resource and share the header parser ([#736](../../issues/736))
- review findings on the five script verbs ([#737](../../issues/737))
- share one transport per pass, note rate limits, skip bare etags ([#832](../../issues/832))

#### heavy

- two validation gaps fail closed ([#514](../../issues/514))
- three non-finite number gaps fail closed ([#527](../../issues/527))
- one runs directory resolver, time-ordered ledger rows ([#523](../../issues/523))
- rollup refreshes its default file, starved runs leave CPU rates alone ([#534](../../issues/534))
- lane doctor matches holders exactly and names the wait factor ([#515](../../issues/515))
- status shows recent bypasses, one takeoff role constant ([#513](../../issues/513))
- a malformed recent row cannot crash the status view ([#541](../../issues/541))
- wait-factor default from the constant, refuse a pipe in key segments ([#545](../../issues/545))

#### hygiene

- a future mtime reads as zero age ([#675](../../issues/675))
- key session planning on leaf_ticket ([#661](../../issues/661))
- resolve five low review notes from ticket 648 ([#671](../../issues/671))
- note unreadable live listing for unproven-only rules ([#674](../../issues/674))
- three low notes (docstring scope, guard allow-list, refusal test) ([#676](../../issues/676))

#### init

- the converge refusal names its real reason ([#724](../../issues/724))
- name an absent [profile] table in the split-profile refusal ([#730](../../issues/730))
- name the missing default key for an empty [profile] table ([#731](../../issues/731))

#### launch

- one unit prefix, register agents before they start ([#149](../../issues/149))
- refuse a missing delegation early and harden profile recording ([#313](../../issues/313))
- pass an explicit empty role to the gate ([#391](../../issues/391))
- apply resolved profile options to the per-launch config ([#461](../../issues/461))

#### merge

- one SHA pattern and a lock-free --plan ([#475](../../issues/475))
- a skipped checks gate reads no pending count ([#625](../../issues/625))
- widen is_test_path beyond test and tests directories ([#785](../../issues/785))
- repair the master merge and supersede forged records ([#801](../../issues/801))

#### resources

- harden foreign claims and align the doctor with the gate ([#300](../../issues/300))
- create slices with systemctl start and set-property ([#386](../../issues/386))
- a ceiling-0 project reserves no share of the host budget ([#606](../../issues/606))
- share one MemTotal MB resolver with heavy ([#652](../../issues/652))

#### sync

- exit 1 on a rejected read, never 3 ([#418](../../issues/418))
- a pull request is never offered as a ticket ([#423](../../issues/423))
- a malformed stored status must not crash the pass ([#619](../../issues/619))
- gate board poll REST reads on the stored snapshot ([#768](../../issues/768))
- close round-1 gaps in per-pass GitHub cost ([#805](../../issues/805))

#### takeoff

- one spelling map and the matched entry's own settings ([#521](../../issues/521))
- parse the project file once, keep the relative clone path pin ([#549](../../issues/549))
- the leak terms are resolved once per gate ([#617](../../issues/617))

### Security

- serve: answer 421 to a non-loopback Host on loopback binds ([#802](../../issues/802))

### Changed

- takeoff: define the check statuses once ([#430](../../issues/430))
- rename the project from corral to korapy ([#442](../../issues/442))
- drive: drop unused pulls_check_needed parameters, update the doc ([#614](../../issues/614))
- board: the sweep plan uses one public status accessor ([#616](../../issues/616))
- eligibility: the no-entry skip line has one source ([#626](../../issues/626))
- drive: use canonical day string and drop dead flock alias ([#810](../../issues/810))
- Update README.md

### Documentation

- accounts, models and quota design ([#40](../../issues/40))
- release readiness, an honest README, project files and CI ([#85](../../issues/85))
- design the muse runtime adapter ([#91](../../issues/91))
- design the dashboard API ([#102](../../issues/102))
- design the dispatch loop ([#106](../../issues/106))
- design corral new ([#114](../../issues/114))
- name the muse runtime in README and docs ([#121](../../issues/121))
- design the board-field tracker variant ([#134](../../issues/134))
- add the project logo as an SVG and show it in the README ([#175](../../issues/175))
- eligibility: fix the base fallback docstring and annotate import errors ([#197](../../issues/197))
- design host resource governance ([#204](../../issues/204))
- design the multi-host hub and aggregated dashboard ([#205](../../issues/205))
- serve: require one clock for board freshness and pin stream shedding ([#227](../../issues/227))
- new: decide the default branch fallback and bare --resume ([#228](../../issues/228))
- design agent profiles with local and per-ticket scope ([#242](../../issues/242))
- design the standard project board and its provisioning ([#315](../../issues/315))
- document the resources surface and remove the stopgap ([#316](../../issues/316))
- design the web dashboard ([#317](../../issues/317))
- design agent ergonomics for driving corral from the shell ([#363](../../issues/363))
- record the board spike results in the board standard ([#376](../../issues/376))
- design a heavy lane for the CPU and memory heavy parts of agent work ([#389](../../issues/389))
- doctor: note the gatherer-unreachable tails in the remote and labels rows ([#393](../../issues/393))
- takeoff: name planned in the exit-code line ([#408](../../issues/408))
- readme: name planned in the takeoff status list ([#419](../../issues/419))
- muse: name the profile runtime after the cutover ([#444](../../issues/444))
- design for one tracker-repo resolver ([#646](../../issues/646))
- muse: fix five accuracy issues found by the loop's reviewer ([#468](../../issues/468))
- the coordinator skill file with a parser-conformance test ([#478](../../issues/478))
- guide: document korapy repo rename ([#498](../../issues/498))
- an operator's guide for running korapy on one host ([#484](../../issues/484))
- design for project-declared hygiene rules ([#500](../../issues/500))
- guide: repo rename backup and refusal wording ([#505](../../issues/505))
- precision fixes to the hygiene design ([#519](../../issues/519))
- repo: help text and docs name stale agent entries ([#511](../../issues/511))
- heavy: both rollup writes are atomic ([#554](../../issues/554))
- heavy: the rollup docstrings say both writes are atomic ([#608](../../issues/608))
- a real README front door, reference detail moved to docs ([#564](../../issues/564))
- loop: the registry defaults point at the settings table ([#628](../../issues/628))
- readme: the CI badge and the clone URL, the approved exception ([#581](../../issues/581))
- merge: the wait follow-ups, one timeout check, two pinned short-circuits ([#615](../../issues/615))
- guard: drive.agent_host in docs/04 joins the every-mention pin ([#635](../../issues/635))
- design for loop reviewers that always leave a record ([#654](../../issues/654))
- design for area locks in the dispatch loop ([#697](../../issues/697))
- github: design one place for every GitHub call ([#734](../../issues/734))
- tui: design the ratatui dashboard sub-project ([#745](../../issues/745))
- tests: design fast integration scenario tier ([#752](../../issues/752))
- loop: address round 4 review findings on docs/22 ([#790](../../issues/790))
- usage: use generic stand-ins for second provider in doc 23 ([#791](../../issues/791))
- architecture: add brief coverage index and shorten options ([#797](../../issues/797))
- web: visual system, themes and refined mockups ([#840](../../issues/840))

- 34 test, build, chore and ci commits.

</details>
