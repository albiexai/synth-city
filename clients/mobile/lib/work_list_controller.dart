import 'dart:collection';

import 'package:flutter/foundation.dart';

import 'factory_client.dart';

enum WorkRead { firstPage, nextPage }

enum _ScopeControl { hidden, available, unsupported }

/// One route owns one controller; changing filters starts a new result set.
class WorkListController extends ChangeNotifier {
  WorkListController(
    this._client,
    this._origin, {
    required String category,
    int? teamId,
    bool startAllTime = false,
    int? campaignId,
    required this.onSignInRequired,
  }) : _category = category,
       _teamId = teamId,
       _entryCampaignId = campaignId,
       _allTime = startAllTime;

  final FactoryClient _client;
  final Uri _origin;
  final VoidCallback onSignInRequired;
  final _items = <WorkItem>[];
  late final items = UnmodifiableListView(_items);

  String _category;
  String get category => _category;
  int? _teamId;
  int? get teamId => _teamId;
  String? _nextCursor;
  int? _total;
  int? get total => _total;
  WorkCampaign? _campaign;
  WorkCampaign? get campaign => _campaign;
  // Keep the campaign the user opened across category and scope switches.
  // Choosing a different team returns to that team's normal scope discovery.
  int? _entryCampaignId;
  _ScopeControl _scopeControl = _ScopeControl.hidden;
  bool get canChooseScope =>
      _scopeControl == _ScopeControl.available ||
      (!_allTime && _discoveryRefusal != null);
  bool _allTime;
  bool get allTime => _allTime;
  WorkRead? _pending;
  WorkRead? get pending => _pending;
  WorkRead? _failed;
  WorkRead? get failed => _failed;
  ReadForbidden? _listRefusal;
  // Discovery depends on the team, not the category. Never poll a refused
  // lookup or silently widen the list; an explicit All time needs no lookup.
  ReadForbidden? _discoveryRefusal;
  ReadForbidden? get refusal =>
      _listRefusal ?? (_allTime ? null : _discoveryRefusal);
  int _loadedPages = 0;
  DateTime? _lastRead;
  DateTime? get lastRead => _lastRead;
  bool _unknownTeam = false;
  bool get unknownTeam => _unknownTeam;
  bool _signInRequired = false;
  bool get signInRequired => _signInRequired;
  bool get eligible => !_unknownTeam && !_signInRequired && refusal == null;
  bool get canRefresh => _pending == null && eligible;
  bool get hasMore => _nextCursor != null;

  int _generation = 0;
  bool _disposed = false;

  void selectFilter({required String category, int? teamId}) {
    if (_signInRequired || (_category == category && _teamId == teamId)) return;
    _generation++;
    _category = category;
    if (_teamId != teamId) {
      _entryCampaignId = null;
      _discoveryRefusal = null;
    }
    _teamId = teamId;
    _clearResults();
    notifyListeners();
  }

  void selectScope({required bool allTime}) {
    if (!canChooseScope || _allTime == allTime || _signInRequired || _unknownTeam) return;
    _generation++;
    _allTime = allTime;
    _clearResults();
    _scopeControl = _ScopeControl.available;
    notifyListeners();
  }

  void _clearResults() {
    _items.clear();
    _nextCursor = null;
    _total = null;
    _campaign = null;
    _scopeControl = _ScopeControl.hidden;
    _unknownTeam = false;
    _failed = null;
    _listRefusal = null;
    _loadedPages = 0;
    _lastRead = null;
  }

  Future<void> refresh({bool Function()? isVisible}) async {
    if (canRefresh && (isVisible?.call() ?? true)) {
      await _read(WorkRead.firstPage, isVisible: isVisible);
    }
  }

  Future<void> loadMore({bool Function()? isVisible}) async {
    if (canRefresh && hasMore && _failed != WorkRead.firstPage) {
      await _read(WorkRead.nextPage, isVisible: isVisible);
    }
  }

  Future<int?> _activeCampaignId() async {
    final team = _teamId;
    final page = await _client.campaigns(
      _origin,
      status: CampaignFilter.live,
      teamId: team,
      limit: 1,
    );
    if (page.items.length != 1 || (team == null && page.nextCursor != null)) {
      return null;
    }
    final row = page.items.single;
    if (row.teamId == null || (team != null && row.teamId != team)) return null;
    return switch (row.status) {
      CampaignStatus.active || CampaignStatus.finishing => row.id,
      _ => null,
    };
  }

  Future<void> _read(WorkRead mode, {bool Function()? isVisible}) async {
    final generation = _generation;
    _pending = mode;
    notifyListeners();
    try {
      var append = mode == WorkRead.nextPage;
      var campaignId = _campaign?.id;
      var control = _scopeControl;
      if (!append) {
        int? candidate;
        try {
          if (_discoveryRefusal == null) {
            candidate = _entryCampaignId ?? await _activeCampaignId();
          }
          control = candidate == null ? _ScopeControl.hidden : _ScopeControl.available;
        } on ReadForbidden catch (error) {
          if (generation != _generation) return;
          _discoveryRefusal = error;
          if (!_allTime) {
            _clearResults();
            return;
          }
          control = _ScopeControl.hidden;
        } on FactoryReadException catch (error) {
          // All time is an explicit choice, not a result of discovery. Its
          // list is still useful if the optional campaign read is unavailable.
          if (!_allTime || error is SignInRequired ||
              error is FactoryRateLimited || error is UnknownTeam) rethrow;
        }
        if (generation != _generation) return;
        campaignId = _allTime ? null : candidate;
        if (campaignId != null && _scopeControl != _ScopeControl.unsupported) {
          // A controller can report a live campaign but fail to read its
          // membership. Keep All time reachable without attributing any rows.
          _scopeControl = _ScopeControl.available;
        }
      }

      // Reconcile loaded pages along the new cursor chain only while they
      // describe the same scope. Never append all-time rows to campaign rows.
      var cursor = append ? _nextCursor : null;
      List<WorkItem>? earlier;
      var pages = 0;
      late WorkPage page;
      while (true) {
        if (!(isVisible?.call() ?? true)) return;
        page = await _client.workItems(
          _origin,
          category: _category,
          teamId: _teamId,
          campaignId: campaignId,
          cursor: cursor,
        );
        if (generation != _generation) return;
        if (campaignId != null && page.campaign == null) {
          control = _ScopeControl.unsupported;
          campaignId = null;
          if (cursor != null) {
            // The controller stopped honouring the filter mid-window. Its
            // cursor page isn't the beginning of the all-time result set.
            _clearResults();
            _scopeControl = control;
            _pending = mode = WorkRead.firstPage;
            notifyListeners();
            append = false;
            earlier = null;
            pages = 0;
            cursor = null;
            continue;
          }
        }
        pages++;
        if (append || pages >= _loadedPages || page.nextCursor == null ||
            page.campaign?.id != _campaign?.id) break;
        (earlier ??= []).addAll(page.items);
        cursor = page.nextCursor;
      }
      if (append) {
        _loadedPages++;
      } else {
        _items.clear();
        if (earlier != null) _items.addAll(earlier);
        _loadedPages = pages;
      }
      _campaign = page.campaign;
      _scopeControl = control;
      _items.addAll(page.items);
      _total = page.total;
      _nextCursor = page.nextCursor;
      _lastRead = _client.now();
      _unknownTeam = false;
      _failed = null;
    } on SignInRequired {
      // A 401 is about the controller session, not this filter or route.
      if (!_disposed) {
        _generation++;
        _clearResults();
        _pending = null;
        _signInRequired = true;
        notifyListeners();
      }
      onSignInRequired();
    } on UnknownTeam {
      if (generation != _generation) return;
      _clearResults();
      _unknownTeam = true;
    } on ReadForbidden catch (error) {
      if (generation != _generation) return;
      final scope = _scopeControl;
      _clearResults();
      _scopeControl = scope;
      _listRefusal = error;
    } on FactoryReadException {
      if (generation == _generation) {
        _unknownTeam = false;
        _failed = mode;
      }
    } finally {
      if (!_disposed) {
        _pending = null;
        notifyListeners();
      }
    }
  }

  @override
  void dispose() {
    _disposed = true;
    _generation++;
    super.dispose();
  }
}
