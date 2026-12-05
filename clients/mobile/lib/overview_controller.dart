import 'dart:async';

import 'package:flutter/foundation.dart';

import 'factory_client.dart';

enum OverviewStatus { loading, current, stale, unavailable, signInRequired }

enum CampaignDiscovery { current, incomplete, unavailable, stale }

typedef TeamHeadline = ({
  String team,
  int? teamId,
  String selector,
  int? campaignId,
  TeamCampaignProgress? progress,
  bool stale,
});

/// Owns observations for one selected controller. No reads run from build().
class OverviewController extends ChangeNotifier {
  OverviewController(this._client, this._origin, {DateTime Function()? clock})
    : _clock = clock ?? DateTime.now;

  final FactoryClient _client;
  final DateTime Function() _clock;
  Uri _origin;
  Uri get origin => _origin;
  Object get refreshScope => (_client, _origin);
  DateTime now() => _client.now();
  Duration retryIn() => _client.retryIn(_origin);
  String? _factoryName;
  String? get factoryName => _factoryName;
  bool _nameRequested = false;
  Overview? _observation;
  Overview? get observation => _observation;
  DateTime? _lastRead;
  DateTime? get lastRead => _lastRead;
  OverviewStatus _status = OverviewStatus.loading;
  OverviewStatus get status => _status;
  bool _busy = false;
  bool get canRefresh => !_busy && _status != OverviewStatus.signInRequired;
  int _generation = 0;
  List<TeamHeadline> _headlines = const [];
  Iterable<TeamHeadline> get headlines => _headlines;
  CampaignDiscovery _discovery = CampaignDiscovery.current;
  CampaignDiscovery get discovery => _discovery;
  bool _interrupted = false;
  bool get interrupted => _interrupted;

  void _clearHeadlines() {
    _headlines = const [];
    _discovery = CampaignDiscovery.current;
    _interrupted = false;
  }

  // A read from a popped route still belongs to this session. A response
  // from a previous selection of the same URL does not.
  VoidCallback get onSignInRequired {
    final generation = _generation;
    return () => _requireSignIn(generation);
  }

  void _requireSignIn(int generation) {
    if (generation != _generation) return;
    _generation++;
    _busy = false;
    _factoryName = null;
    _observation = null;
    _lastRead = null;
    _clearHeadlines();
    _status = OverviewStatus.signInRequired;
    notifyListeners();
  }

  void selectOrigin(Uri origin) {
    if (origin == _origin) return;
    _generation++;
    _origin = origin;
    _factoryName = null;
    _nameRequested = false;
    _observation = null;
    _lastRead = null;
    _clearHeadlines();
    _busy = false;
    _status = OverviewStatus.loading;
    notifyListeners(); // The newly visible origin owns its initial read.
  }

  Future<void> _readName(int generation) async {
    try {
      final name = await _client.factoryName(_origin);
      if (generation != _generation || name == null) return;
      _factoryName = name;
      notifyListeners();
    } on SignInRequired {
      _requireSignIn(generation);
    } on FactoryRateLimited {
      if (generation != _generation) return;
      _nameRequested = false; // Try on a visible refresh after shared backoff.
      notifyListeners();
    } on FactoryReadException {
      // Optional identity: keep the origin alone, without affecting counts.
    }
  }

  Future<void> _readHeadlines(int generation, bool Function()? visible) async {
    bool canContinue() {
      if (generation != _generation) return false;
      if (visible == null || visible()) return true;
      _interrupted = true;
      return false;
    }

    final rows = <Campaign>[];
    final teamCounts = <int, int>{};
    final campaignIds = <int>{};
    final repeatedIds = <int>{};
    var expected = 0;
    var received = 0;
    final cursors = <String>{};
    var incompletePages = false;
    var unidentifiedRows = false;
    final readableTeams = <int>{};
    String? cursor;
    do {
      if (!canContinue()) return;
      try {
        final page = await _client.campaigns(
          _origin,
          status: CampaignFilter.live,
          limit: 100,
          cursor: cursor,
        );
        if (generation != _generation) return;
        final total = page.total - page.finished;
        if (total > expected) expected = total;
        received += page.items.length;
        for (final row in page.items) {
          if (row.status == CampaignStatus.finished) continue;
          if (campaignIds.add(row.id)) {
            rows.add(row);
          } else {
            repeatedIds.add(row.id);
          }
          final team = row.teamId;
          if (team != null) teamCounts.update(team, (n) => n + 1, ifAbsent: () => 1);
          if (team == null || row.status == CampaignStatus.unknown) {
            unidentifiedRows = true;
          } else {
            readableTeams.add(team);
          }
        }
        cursor = page.nextCursor;
        if (cursor != null && !cursors.add(cursor)) {
          incompletePages = true;
          break;
        }
      } on SignInRequired {
        rethrow;
      } on FactoryReadException {
        if (generation != _generation) return;
        if (cursor == null) {
          _discovery = _headlines.isEmpty
              ? CampaignDiscovery.unavailable
              : CampaignDiscovery.stale;
          return;
        }
        incompletePages = true;
        break;
      }
    } while (cursor != null);

    if (received < expected) incompletePages = true;
    // Master exposes campaign counts only at team scope. Read each summary
    // once, but join it only when the full list identifies a unique campaign.
    final summaries = <int, TeamCampaignProgress?>{};
    final failed = <int>{};
    for (final team in readableTeams) {
      if (!canContinue()) return;
      if (retryIn() > Duration.zero) {
        failed.add(team);
      } else {
        try {
          final summary = await _client.teamSummary(_origin, team);
          if (generation != _generation) return;
          summaries[team] = summary.activeCampaign;
        } on SignInRequired {
          rethrow;
        } on UnknownTeam {
          // A removed team is not a transient failure: don't use its cache.
        } on FactoryReadException {
          failed.add(team);
        }
      }
    }
    final prior = {
      for (final row in _headlines)
        if (row.campaignId != null && row.progress != null)
          (row.teamId, row.campaignId): row.progress,
    };
    final next = <TeamHeadline>[];
    for (final row in rows) {
      // Pagination may repeat an ID. Show it once, without choosing between
      // potentially conflicting team names, selectors or counts.
      final repeated = repeatedIds.contains(row.id);
      final team = repeated ? null : row.teamId;
      final name = repeated ? null : row.teamName?.trim();
      final unique = !incompletePages &&
          row.status != CampaignStatus.unknown &&
          team != null && teamCounts[team] == 1;
      final cached = unique && failed.contains(team) ? prior[(team, row.id)] : null;
      final progress = unique ? summaries[team] ?? cached : null;
      next.add((
        team: team == null
            ? (name == null || name.isEmpty ? 'Team unknown' : name)
            : (name == null || name.isEmpty ? 'Team #$team' : '$name · #$team'),
        teamId: team,
        selector: repeated || row.selector.trim().isEmpty ? 'Campaign #${row.id}' : row.selector,
        campaignId: progress == null ? null : row.id,
        progress: progress,
        stale: cached != null,
      ));
    }
    if (generation != _generation) return;
    _headlines = next;
    _discovery = incompletePages || unidentifiedRows
        ? CampaignDiscovery.incomplete
        : CampaignDiscovery.current;
  }

  Future<void> refresh({bool Function()? visible}) async {
    if (!canRefresh) return;
    final generation = _generation;
    _busy = true;
    _interrupted = false;
    if (_observation == null) _status = OverviewStatus.loading;
    final read = _client.overview(_origin);
    // Instance metadata is stable for the backend's lifetime. Request it
    // once per selection, without making overview freshness wait for it.
    if (!_nameRequested) {
      _nameRequested = true;
      unawaited(_readName(generation));
    }
    notifyListeners();
    try {
      final value = await read;
      if (generation != _generation) return;
      _observation = value;
      _lastRead = _clock();
      _status = OverviewStatus.current;
      // Show counts without waiting for campaign discovery and team summaries.
      notifyListeners();
      await _readHeadlines(generation, visible);
    } on SignInRequired {
      _requireSignIn(generation);
    } on FactoryReadException {
      if (generation != _generation) return;
      _status = _observation == null
          ? OverviewStatus.unavailable
          : OverviewStatus.stale;
      if (_headlines.isNotEmpty) _discovery = CampaignDiscovery.stale;
    } finally {
      if (generation == _generation) {
        _busy = false;
        notifyListeners();
      }
    }
  }

  @override
  void dispose() {
    _generation++;
    _client.close();
    super.dispose();
  }
}
