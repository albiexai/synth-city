import 'dart:async';

import 'package:flutter/foundation.dart';

import 'factory_client.dart';

enum OverviewStatus { loading, current, stale, unavailable, signInRequired }

enum CampaignDiscovery { current, incomplete, unavailable, stale }

typedef TeamHeadline = ({
  String team,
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
  Map<int, TeamHeadline> _headlines = const {};
  Iterable<TeamHeadline> get headlines => _headlines.values;
  CampaignDiscovery _discovery = CampaignDiscovery.current;
  CampaignDiscovery get discovery => _discovery;
  bool _interrupted = false;
  bool get interrupted => _interrupted;

  void _clearHeadlines() {
    _headlines = const {};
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

    final teams = <int, ({String label, int? campaignId})>{};
    final cursors = <String>{};
    var incomplete = false;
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
        for (final row in page.items) {
          if (row.status == CampaignStatus.finished) continue;
          final id = row.teamId;
          if (id == null || row.status == CampaignStatus.unknown) {
            incomplete = true;
            continue;
          }
          final existing = teams[id];
          if (existing == null) {
            final name = row.teamName;
            teams[id] = (
              label: name == null || name.trim().isEmpty
                  ? 'Team #$id'
                  : '$name · #$id',
              campaignId: row.id,
            );
          } else if (existing.campaignId != null &&
              existing.campaignId != row.id) {
            // The team summary has no campaign ID. An ambiguous join is fine
            // for a fresh team figure but cannot identify a cached figure.
            teams[id] = (label: existing.label, campaignId: null);
          }
        }
        cursor = page.nextCursor;
        if (cursor != null && !cursors.add(cursor)) {
          incomplete = true;
          break;
        }
      } on SignInRequired {
        rethrow;
      } on FactoryReadException {
        if (generation != _generation) return;
        if (teams.isEmpty) {
          _discovery = _headlines.isEmpty
              ? CampaignDiscovery.unavailable
              : CampaignDiscovery.stale;
          return;
        }
        incomplete = true;
        break;
      }
    } while (cursor != null);

    final next = <int, TeamHeadline>{};
    for (final team in teams.entries) {
      if (!canContinue()) return;
      TeamCampaignProgress? progress;
      if (retryIn() <= Duration.zero) {
        try {
          final summary = await _client.teamSummary(_origin, team.key);
          if (generation != _generation) return;
          progress = summary.activeCampaign;
          // A campaign can finish between discovery and the cached summary.
          if (progress == null) continue;
        } on SignInRequired {
          rethrow;
        } on UnknownTeam {
          continue; // Removed between discovery and its summary.
        } on FactoryReadException {
          // One unreadable team must not hide another team's good figures.
        }
      }
      final campaignId = team.value.campaignId;
      final prior = _headlines[team.key];
      final cached = progress == null &&
          campaignId != null &&
          prior?.campaignId == campaignId &&
          prior?.progress != null;
      next[team.key] = (
        team: team.value.label,
        campaignId: campaignId,
        progress: cached ? prior!.progress : progress,
        stale: cached,
      );
    }
    if (generation != _generation) return;
    _headlines = next;
    _discovery = incomplete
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
