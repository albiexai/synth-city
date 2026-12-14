import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import 'brand.dart';
import 'factory_client.dart';
import 'read_components.dart';
import 'recent_controllers.dart';
import 'relative_time.dart';
import 'session_store.dart';
import 'visible_refresh.dart';

class FactoriesScreen extends StatefulWidget {
  const FactoriesScreen({
    super.key,
    required this.recents,
    required this.client,
    required this.onOpen,
  });

  final RecentControllers recents;
  final FactoryClient client;
  final ValueChanged<Uri> onOpen;

  @override
  State<FactoriesScreen> createState() => _FactoriesScreenState();
}

class _FactoriesScreenState extends State<FactoriesScreen> {
  final rows = <Uri, GlobalKey>{};
  Uri? removing;

  Future<void> _refresh() async {
    if (widget.recents.storageFailed) await widget.recents.load();
    if (!mounted || removing != null) return;
    await Future.wait([
      for (final key in rows.values)
        if (key.currentContext case final row?) VisibleRefresh.manual(row),
    ]);
  }

  Future<void> _add() async {
    final next = await showDialog<Uri>(
      context: context,
      builder: (_) => const _AddressDialog(),
    );
    if (mounted && next != null) widget.onOpen(next);
  }

  Future<void> _remove(Uri origin) async {
    final confirmed = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        scrollable: true,
        title: const Text('Remove factory?'),
        content: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(origin.origin, textDirection: TextDirection.ltr),
            const SizedBox(height: 12),
            const Text(
              'This phone will try to sign out, then forget the address and session even if the factory is unreachable.',
            ),
          ],
        ),
        actions: [
          TextButton(
            onPressed: () => Navigator.pop(context),
            child: const Text('Cancel'),
          ),
          FilledButton(
            onPressed: () => Navigator.pop(context, true),
            child: const Text('Remove'),
          ),
        ],
      ),
    );
    if (!mounted || confirmed != true) return;
    setState(() => removing = origin);
    await widget.recents.forget(origin);
    if (!mounted) return;
    setState(() {
      removing = null;
      if (!widget.recents.entries.any((e) => e.origin == origin))
        rows.remove(origin);
    });
  }

  @override
  Widget build(BuildContext context) => ListenableBuilder(
    listenable: widget.recents,
    builder: (context, _) {
      final entries = widget.recents.entries;
      final busy = removing != null;
      return Scaffold(
        appBar: AppBar(
          toolbarHeight:
              kToolbarHeight * MediaQuery.textScalerOf(context).scale(16) / 16,
          title: const Text('Factories'),
          actions: [
            if (entries.isNotEmpty)
              IconButton(
                tooltip: 'Refresh factories',
                onPressed: busy ? null : _refresh,
                icon: const Icon(Icons.refresh),
              ),
            IconButton(
              tooltip: 'Add factory',
              onPressed: busy ? null : _add,
              icon: const Icon(Icons.add),
            ),
          ],
        ),
        body: SafeArea(
          child: Align(
            alignment: Alignment.topCenter,
            child: ConstrainedBox(
              constraints: const BoxConstraints(maxWidth: 640),
              child: RefreshIndicator(
                onRefresh: _refresh,
                child: SingleChildScrollView(
                  physics: const AlwaysScrollableScrollPhysics(),
                  padding: const EdgeInsets.fromLTRB(16, 8, 16, 24),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.stretch,
                    children: [
                      if (widget.recents.storageFailed)
                        ReadNotice(
                          icon: Icons.lock_outline,
                          title: 'Local storage unavailable',
                          message:
                              'Unlock the phone and try again. Changes may not be saved.',
                          action: 'Retry',
                          onAction: busy ? null : _refresh,
                        ),
                      if (entries.isEmpty && !widget.recents.storageFailed) ...[
                        const SizedBox(height: 32),
                        const Align(
                          alignment: AlignmentDirectional.centerStart,
                          child: CompactLogo(),
                        ),
                        const SizedBox(height: 28),
                        Text(
                          'No saved factories',
                          style: Theme.of(context).textTheme.headlineSmall,
                        ),
                        const SizedBox(height: 8),
                        const Text(
                          'Connect with the full HTTPS address of a factory you trust.',
                        ),
                        const SizedBox(height: 20),
                        FilledButton(
                          onPressed: _add,
                          child: const Text('Add factory'),
                        ),
                      ],
                      for (final entry in entries)
                        Padding(
                          key: ValueKey('factory-${entry.origin}'),
                          padding: const EdgeInsets.only(bottom: 12),
                          child: _FactoryRow(
                            entry: entry,
                            client: widget.client,
                            recents: widget.recents,
                            refreshKey: rows.putIfAbsent(
                              entry.origin,
                              GlobalKey.new,
                            ),
                            onOpen: busy
                                ? null
                                : () => widget.onOpen(entry.origin),
                            onRemove: busy ? null : () => _remove(entry.origin),
                            removing: removing == entry.origin,
                          ),
                        ),
                    ],
                  ),
                ),
              ),
            ),
          ),
        ),
      );
    },
  );
}

enum _State {
  checking('Checking', Icons.sync),
  signedIn('Signed in', Icons.check_circle_outline, ChipTone.success),
  signedOut('Sign in needed', Icons.lock_outline, ChipTone.warning),
  unreachable('Not reachable from this network', Icons.cloud_off_outlined),
  locked('Unlock phone to check session', Icons.lock_outline),
  limited('Rate limited', Icons.hourglass_bottom),
  forbidden('Not allowed', Icons.block),
  unavailable('Counts unavailable', Icons.info_outline),
  removing('Removing', Icons.sync);

  const _State(this.label, this.icon, [this.tone = ChipTone.quiet]);
  final String label;
  final IconData icon;
  final ChipTone tone;
}

class _FactoryRow extends StatefulWidget {
  const _FactoryRow({
    required this.entry,
    required this.client,
    required this.recents,
    required this.refreshKey,
    required this.onOpen,
    required this.onRemove,
    required this.removing,
  });
  final RecentController entry;
  final FactoryClient client;
  final RecentControllers recents;
  final GlobalKey refreshKey;
  final VoidCallback? onOpen, onRemove;
  final bool removing;

  @override
  State<_FactoryRow> createState() => _FactoryRowState();
}

class _FactoryRowState extends State<_FactoryRow> {
  _State state = _State.checking;
  ({int attention, int review})? counts;
  bool interrupted = false;
  Uri get origin => widget.entry.origin;

  bool _visible() {
    if (!mounted) return false;
    interrupted = widget.onOpen == null || !VisibleRefresh.isVisible(context);
    return !interrupted;
  }

  Future<void> _read() async {
    if (!_visible()) return;
    if (widget.client.retryIn(origin) > Duration.zero) {
      setState(() {
        state = _State.limited;
        counts = null;
      });
      return;
    }
    var reachable = false;
    var next = _State.signedOut;
    ({int attention, int review})? result;
    try {
      await widget.client.health(origin);
      if (!_visible()) return;
      reachable = true;
      final session = await const SessionStore().read(origin);
      if (!_visible()) return;
      if (session != null) {
        result = await widget.client.factoryCounts(session);
        next = _State.signedIn;
      }
      if (!mounted || widget.removing) return;
      await widget.recents.observe(origin, signedIn: session != null);
    } on SignInRequired {
      if (!mounted || widget.removing) return;
      // A public probe never carried this factory's session.
      if (reachable) await widget.recents.expire(origin);
    } on ReadForbidden {
      next = _State.forbidden;
    } on FactoryRateLimited {
      next = _State.limited;
    } on FactoryReadException {
      next = reachable ? _State.unavailable : _State.unreachable;
    } on PlatformException {
      next = _State.locked;
    } on MissingPluginException {
      next = _State.locked;
    }
    if (mounted) {
      setState(() {
        state = next;
        counts = result;
      });
    }
  }

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final status = widget.removing ? _State.removing : state;
    final display = status == _State.signedIn ? widget.entry.name : null;
    // Each row owns its normal refresh deadline and 429 backoff. The one
    // shared scope serializes whole health → session → overview sequences.
    return VisibleRefresh(
      scope: widget.recents,
      enabled: widget.onOpen != null,
      onRefresh: _read,
      retryIn: () => widget.client.retryIn(origin),
      interrupted: () => interrupted,
      now: widget.client.now,
      child: ReadCard(
        key: widget.refreshKey,
        onTap: widget.onOpen,
        padding: const EdgeInsets.fromLTRB(14, 2, 14, 12),
        header: Padding(
          padding: const EdgeInsets.only(left: 14, top: 4, right: 4),
          child: Row(
            children: [
              Expanded(
                child: Align(
                  alignment: AlignmentDirectional.centerStart,
                  child: StatusChip(
                    label: status.label,
                    icon: status.icon,
                    tone: status.tone,
                  ),
                ),
              ),
              IconButton(
                tooltip: 'Remove $origin',
                icon: const Icon(Icons.delete_outline),
                onPressed: widget.onRemove,
              ),
            ],
          ),
        ),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            Row(
              children: [
                Expanded(
                  child: Text(
                    display ?? origin.origin,
                    textDirection: TextDirection.ltr,
                    style: display == null
                        ? theme.textTheme.titleSmall
                        : theme.textTheme.titleLarge,
                  ),
                ),
                Icon(Icons.chevron_right, color: theme.colorScheme.primary),
              ],
            ),
            if (display != null)
              Text(
                origin.origin,
                textDirection: TextDirection.ltr,
                style: theme.textTheme.bodyMedium!.copyWith(
                  color: theme.colorScheme.onSurfaceVariant,
                ),
              ),
            if (widget.entry.lastSeenAt case final seen?)
              Align(
                alignment: AlignmentDirectional.centerStart,
                child: RelativeReadTime(time: seen, clock: widget.client.now),
              ),
            if (counts case final value? when !widget.removing)
              Wrap(
                spacing: 10,
                runSpacing: 8,
                children: [
                  StatusChip(
                    label: 'Needs you ${value.attention}',
                    icon: Icons.priority_high,
                    tone: value.attention > 0
                        ? ChipTone.warning
                        : ChipTone.quiet,
                  ),
                  StatusChip(
                    label: 'In review ${value.review}',
                    icon: Icons.rate_review_outlined,
                  ),
                ],
              ),
          ],
        ),
      ),
    );
  }
}

class _AddressDialog extends StatefulWidget {
  const _AddressDialog();
  @override
  State<_AddressDialog> createState() => _AddressDialogState();
}

class _AddressDialogState extends State<_AddressDialog> {
  final input = TextEditingController();
  String? error;

  @override
  void dispose() {
    input.dispose();
    super.dispose();
  }

  void _connect() {
    try {
      final origin = FactoryClient.parseOrigin(input.text);
      if (!FactoryClient.allowsRead(origin)) {
        setState(() => error = 'Use HTTPS for this factory.');
        return;
      }
      Navigator.pop(context, origin);
    } on FormatException {
      setState(
        () => error =
            'Enter an address without credentials, path, query or fragment.',
      );
    }
  }

  @override
  Widget build(BuildContext context) => AlertDialog(
    scrollable: true,
    title: const Text('Add factory'),
    content: Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        const Text('Check the full HTTPS address before connecting.'),
        const SizedBox(height: 16),
        TextField(
          controller: input,
          keyboardType: TextInputType.url,
          textInputAction: TextInputAction.done,
          maxLines: null,
          autocorrect: false,
          enableSuggestions: false,
          enableIMEPersonalizedLearning: false,
          onChanged: (_) {
            if (error != null) setState(() => error = null);
          },
          decoration: InputDecoration(
            labelText: 'Factory address',
            errorText: error,
            errorMaxLines: 8,
          ),
        ),
        const SizedBox(height: 16),
        Wrap(
          alignment: WrapAlignment.end,
          spacing: 8,
          children: [
            TextButton(
              onPressed: () => Navigator.pop(context),
              child: const Text('Cancel'),
            ),
            FilledButton(onPressed: _connect, child: const Text('Connect')),
          ],
        ),
      ],
    ),
  );
}
