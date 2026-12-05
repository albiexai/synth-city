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

final _githubOrigin = Uri.https('github.com');
final _githubOwner = RegExp(r'[A-Za-z0-9][A-Za-z0-9-]{0,38}');
final _githubName = RegExp(r'[A-Za-z0-9._-]{1,100}');

bool _matchesWhole(RegExp pattern, String value) =>
    pattern.matchAsPrefix(value)?.end == value.length;

({String owner, String name})? _githubRepository(Object? value) {
  if (value case {'owner': String owner, 'name': String name}) {
    if (_matchesWhole(_githubOwner, owner) &&
        _matchesWhole(_githubName, name) &&
        name != '.' &&
        name != '..') {
      return (owner: owner, name: name);
    }
  }
  return null;
}

final class GitHubReference {
  const GitHubReference._(this.number, this.url);

  // Keep the reported number for display, but never coerce it to make a URL.
  final String? number;
  final Uri? url;

  static GitHubReference _decode(
    Object? number,
    ({String owner, String name})? repository,
    String resource,
  ) {
    final text = switch (number) {
      num n => n.toString(),
      String s when s.isNotEmpty => s,
      _ => null,
    };
    final url = number is int && number > 0 && repository != null
        ? _githubOrigin.replace(
            pathSegments: [repository.owner, repository.name, resource, text!],
          )
        : null;
    return GitHubReference._(text, url);
  }
}

final class WorkItem {
  const WorkItem._({
    required this.id,
    required this.issue,
    required this.pullRequest,
    required this.title,
    required this.state,
    required this.dependencyIssue,
    required this.splitProgress,
    required this.category,
    required this.owner,
    required this.ownerSlotId,
    required this.teamId,
    required this.teamName,
    required this.repository,
    required this.waitingSummary,
  });

  final int id;
  final GitHubReference issue;
  final GitHubReference? pullRequest;
  final String title;
  final String state;
  final int? dependencyIssue;
  final ({int total, int merged})? splitProgress;
  final String category;
  final String? owner;
  final int? ownerSlotId;
  final int teamId;
  final String teamName;
  final String? repository;
  final String? waitingSummary;

  static WorkItem _decode(Object? value) {
    final row = _expect<_Json>(value);
    final item = _expect<_Json>(row['item']);
    final team = _expect<_Json>(row['team']);
    final repository = row['repository'];
    final github = _githubRepository(
      repository is _Json ? repository['github'] : null,
    );
    final pr = item['pr_number'];
    final disposition = _expect<_Json?>(row['display_state']);
    return WorkItem._(
      id: _positiveId(item['id']),
      issue: GitHubReference._decode(item['issue_number'], github, 'issues'),
      pullRequest: pr == null
          ? null
          : GitHubReference._decode(pr, github, 'pull'),
      title: _expect<String>(item['issue_title']),
      // A reported disposition supersedes the raw tracking status. Older
      // factories have no display_state; never infer one from category.
      state:
          (disposition == null ? null : _expect<String>(disposition['kind'])) ??
          _expect<String>(item['dispatch_status']),
      dependencyIssue: switch (disposition) {
        {'kind': 'waiting', 'dependency_issue_number': int n} when n > 0 => n,
        _ => null,
      },
      splitProgress: switch (disposition) {
        {'kind': 'split', 'total_count': int total, 'merged_count': int merged}
            when total > 0 && merged >= 0 && merged <= total =>
          (total: total, merged: merged),
        _ => null,
      },
      category: _expect<String>(row['category']),
      owner: _optionalLabel(row['owner'], 'name'),
      ownerSlotId: switch (row['owner']) {
        {'slot_id': int slot} when slot > 0 => slot,
        _ => null,
      },
      teamId: _positiveId(team['id']),
      teamName: _expect<String>(team['name']),
      repository: switch (repository) {
        {'display_name': String name} when name.isNotEmpty => name,
        _ => null,
      },
      waitingSummary: _optionalLabel(row['waiting'], 'summary'),
    );
  }
}

/// Scope and progress confirmed on this page, not inferred from a request
/// filter, discovery read, or another page from the same cursor chain.
final class WorkCampaign {
  const WorkCampaign._(this.id, this.selector, this.inScope, this.done);

  final int id;
  final String selector;
  final int? inScope;
  final int done;

  static WorkCampaign? _decode(Object? value, int? requestedId) {
    if (value == null) return null; // Controllers before campaign-scoped Work.
    final data = _expect<_Json>(value);
    final id = _positiveId(data['id']);
    final selector = _expect<String>(data['selector']);
    if (id != requestedId || selector.trim().isEmpty || !data.containsKey('in_scope')) {
      throw const FactoryReadException();
    }
    final scope = data['in_scope'];
    return WorkCampaign._(
      id, selector, scope == null ? null : _count(scope), _count(data['done']),
    );
  }
}

final class WorkPage {
  const WorkPage._(this.items, this.nextCursor, this.total, this.campaign);

  final List<WorkItem> items;
  final String? nextCursor;
  final int total;
  final WorkCampaign? campaign;

  static WorkPage _decode(_Json data, String category, int? teamId, int? campaignId) {
    final filters = _expect<_Json>(data['filters']);
    if (filters['category'] != category ||
        _expect<int?>(filters['team_id']) != teamId ||
        (filters['campaign_id'] != null && _expect<int>(filters['campaign_id']) != campaignId)) {
      throw const FactoryReadException();
    }
    final campaign = WorkCampaign._decode(data['campaign'], campaignId);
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
    return WorkPage._(items, cursor, total, campaign);
  }
}
