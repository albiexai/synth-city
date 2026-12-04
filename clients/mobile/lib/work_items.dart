part of 'factory_client.dart';

final class WorkItemGone extends FactoryReadException {
  const WorkItemGone();

  @override
  String toString() => 'Work item no longer available.';
}

T _expect<T>(Object? value) {
  if (value is! T) throw const FactoryReadException();
  return value;
}

int _positiveId(Object? value) {
  if (value is! int || value <= 0) throw const FactoryReadException();
  return value;
}

String? _optionalLabel(Object? reference, String field) => reference == null
    ? null
    : _expect<String>(_expect<_Json>(reference)[field]);

final class WorkItem {
  const WorkItem._({
    required this.id,
    required this.issueNumber,
    required this.title,
    required this.state,
    required this.category,
    required this.owner,
    required this.teamId,
    required this.teamName,
    required this.repository,
    required this.waitingSummary,
  });

  final int id;
  final int issueNumber;
  final String title;
  final String state;
  final String category;
  final String? owner;
  final int teamId;
  final String teamName;
  final String repository;
  final String? waitingSummary;

  static WorkItem _decode(Object? value) {
    final row = _expect<_Json>(value);
    final item = _expect<_Json>(row['item']);
    final team = _expect<_Json>(row['team']);
    return WorkItem._(
      id: _positiveId(item['id']),
      issueNumber: _positiveId(item['issue_number']),
      title: _expect<String>(item['issue_title']),
      // A reported disposition supersedes the raw tracking status. Older
      // factories have no display_state; never infer one from category.
      state:
          _optionalLabel(row['display_state'], 'kind') ??
          _expect<String>(item['dispatch_status']),
      category: _expect<String>(row['category']),
      owner: _optionalLabel(row['owner'], 'name'),
      teamId: _positiveId(team['id']),
      teamName: _expect<String>(team['name']),
      repository: _expect<String>(
        _expect<_Json>(row['repository'])['display_name'],
      ),
      waitingSummary: _optionalLabel(row['waiting'], 'summary'),
    );
  }
}

final class WorkPage {
  const WorkPage._(this.items, this.nextCursor, this.total);

  final List<WorkItem> items;
  final String? nextCursor;
  final int total;

  static WorkPage _decode(_Json data, String category, int? teamId) {
    final filters = _expect<_Json>(data['filters']);
    if (filters['category'] != category ||
        _expect<int?>(filters['team_id']) != teamId) {
      throw const FactoryReadException();
    }
    final total = _expect<int>(data['total']);
    final rows = _expect<List<Object?>>(data['items']);
    final hasMore = _expect<bool>(data['has_more']);
    final cursor = _expect<String?>(data['next_cursor']);
    if (total < rows.length ||
        hasMore != (cursor != null) ||
        (hasMore && (cursor!.isEmpty || rows.isEmpty))) {
      throw const FactoryReadException();
    }
    final items = List<WorkItem>.unmodifiable(
      rows.map((row) {
        final item = WorkItem._decode(row);
        if ((teamId != null && item.teamId != teamId) ||
            (category != 'all' &&
                category != 'open' &&
                item.category != category)) {
          throw const FactoryReadException();
        }
        return item;
      }),
    );
    return WorkPage._(items, cursor, total);
  }
}
