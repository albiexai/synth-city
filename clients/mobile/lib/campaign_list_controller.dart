import 'dart:collection';

import 'package:flutter/foundation.dart';

import 'factory_client.dart';

enum CampaignRead { firstPage, nextPage }

typedef _Position = ({CampaignFilter status, String? cursor});

class CampaignListController extends ChangeNotifier {
  CampaignListController(
    this._client,
    this._origin, {
    required this.onSignInRequired,
  });

  final FactoryClient _client;
  final Uri _origin;
  final VoidCallback onSignInRequired;
  final _items = <Campaign>[];
  late final items = UnmodifiableListView(_items);
  final _ids = <int>{};

  _Position? _next;
  int _loadedPages = 0;
  int? _total;
  int? get total => _total;
  DateTime? _lastRead;
  DateTime? get lastRead => _lastRead;
  CampaignRead? _pending;
  CampaignRead? get pending => _pending;
  CampaignRead? _failed;
  CampaignRead? get failed => _failed;
  bool _signInRequired = false;
  bool get signInRequired => _signInRequired;
  ReadForbidden? _refusal;
  ReadForbidden? get refusal => _refusal;
  bool _disposed = false;
  bool get eligible => !_disposed && !_signInRequired && _refusal == null;
  bool get canRefresh => eligible && _pending == null;
  bool get hasMore => _next != null;

  Future<void> refresh({bool Function()? isVisible}) =>
      _read(CampaignRead.firstPage, isVisible);

  Future<void> loadMore({bool Function()? isVisible}) =>
      _read(CampaignRead.nextPage, isVisible);

  void _clearWindow() {
    _items.clear();
    _ids.clear();
    _loadedPages = 0;
    _next = null;
    _total = null;
    _lastRead = null;
    _failed = null;
  }

  Future<void> _read(CampaignRead mode, bool Function()? isVisible) async {
    final refresh = mode == CampaignRead.firstPage;
    if (!canRefresh ||
        (!refresh && (!hasMore || _failed == CampaignRead.firstPage)) ||
        !(isVisible?.call() ?? true)) {
      return;
    }
    _pending = mode;
    notifyListeners();
    try {
      // A filter has its own cursor chain. Never request finished campaigns
      // before exhausting live ones, even when the latter span several pages.
      _Position? position = refresh
          ? (status: CampaignFilter.live, cursor: null)
          : _next;
      final pages = <CampaignPage>[];
      do {
        if (_disposed || !(isVisible?.call() ?? true)) return;
        final status = position!.status;
        final page = await _client.campaigns(
          _origin,
          status: status,
          cursor: position.cursor,
        );
        if (_disposed) return;
        if (page.nextCursor != null) {
          position = (status: status, cursor: page.nextCursor);
        } else if (status == CampaignFilter.live && page.finished > 0) {
          position = (status: CampaignFilter.finished, cursor: null);
          // No live rows: show the first real page without a Load more tap.
          if (page.items.isEmpty) continue;
        } else {
          position = null;
        }
        pages.add(page);
      } while (position != null &&
          (pages.isEmpty || (refresh && pages.length < _loadedPages)));

      // A refresh follows fresh cursors over the entire loaded window. Publish
      // only a complete window, keeping old rows on transient failure/pause.
      if (refresh) _clearWindow();
      for (final page in pages) {
        for (final row in page.items) {
          // A campaign can move between filters during pagination.
          if (_ids.add(row.id)) _items.add(row);
        }
      }
      _loadedPages += pages.length;
      _next = position;
      _total = pages.last.total;
      _lastRead = _client.now();
      _failed = null;
    } on SignInRequired {
      if (!_disposed) {
        _clearWindow();
        _signInRequired = true;
      }
      // A late 401 still belongs to the session, even after navigation.
      onSignInRequired();
    } on ReadForbidden catch (error) {
      if (!_disposed) {
        _clearWindow();
        _refusal = error;
      }
    } on FactoryReadException {
      if (!_disposed) _failed = mode;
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
    super.dispose();
  }
}
