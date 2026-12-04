import 'package:flutter/material.dart';

import 'blue_hour.dart';
import 'campaigns_screen.dart';
import 'factory_client.dart';
import 'overview_controller.dart';
import 'read_scaffold.dart' show localStamp;
import 'teams_screen.dart';
import 'visible_refresh.dart';
import 'work_screens.dart';

void main() => runApp(const SynthMobile());

class SynthMobile extends StatefulWidget {
  const SynthMobile({super.key, this.client});

  final FactoryClient? client;

  @override
  State<SynthMobile> createState() => _SynthMobileState();
}

class _SynthMobileState extends State<SynthMobile> {
  late final OverviewController controller;
  late final FactoryClient client;
  final navigator = GlobalKey<NavigatorState>();

  @override
  void initState() {
    super.initState();
    client = widget.client ?? FactoryClient();
    controller = OverviewController(client, Uri.parse('http://127.0.0.1:18765'))
      ..addListener(_onObservation);
  }

  void _onObservation() {
    if (controller.status == OverviewStatus.signInRequired) {
      navigator.currentState?.popUntil((route) => route.isFirst);
    }
  }

  void _openWork(String category) {
    final origin = controller.origin;
    final onSignInRequired = controller.onSignInRequired;
    navigator.currentState!.push<void>(
      MaterialPageRoute(
        builder: (_) => WorkListScreen(
          client: client,
          origin: origin,
          category: category,
          onSignInRequired: onSignInRequired,
        ),
      ),
    );
  }

  void _openTeams() {
    final screen = TeamsScreen(
      client: client,
      origin: controller.origin,
      onSignInRequired: controller.onSignInRequired,
    );
    navigator.currentState!.push<void>(
      MaterialPageRoute(builder: (_) => screen),
    );
  }

  void _openCampaigns() {
    final screen = CampaignsScreen(
      client: client,
      origin: controller.origin,
      onSignInRequired: controller.onSignInRequired,
    );
    navigator.currentState!.push<void>(
      MaterialPageRoute(builder: (_) => screen),
    );
  }

  @override
  void dispose() {
    controller.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) => MaterialApp(
    title: 'Synth City',
    navigatorKey: navigator,
    debugShowCheckedModeBanner: false,
    theme: blueHourTheme(Brightness.light),
    darkTheme: blueHourTheme(Brightness.dark),
    themeMode: ThemeMode.system,
    home: _OverviewScreen(
      controller: controller,
      openWork: _openWork,
      openTeams: _openTeams,
      openCampaigns: _openCampaigns,
    ),
  );
}

class _OverviewScreen extends StatelessWidget {
  const _OverviewScreen({
    required this.controller,
    required this.openWork,
    required this.openTeams,
    required this.openCampaigns,
  });

  final OverviewController controller;
  final ValueChanged<String> openWork;
  final VoidCallback openTeams;
  final VoidCallback openCampaigns;

  Future<void> changeController(BuildContext context) async {
    final origin = await showDialog<Uri>(
      context: context,
      builder: (_) => _OriginDialog(current: controller.origin),
    );
    if (origin != null && context.mounted) controller.selectOrigin(origin);
  }

  @override
  Widget build(BuildContext context) {
    final type = Theme.of(context).textTheme;
    return ListenableBuilder(
      listenable: controller,
      builder: (context, _) {
        final observation = controller.observation;
        final signInRequired =
            controller.status == OverviewStatus.signInRequired;
        final wait = controller.retryIn();
        return VisibleRefresh(
          key: ValueKey(controller.origin),
          scope: controller.refreshScope,
          enabled: !signInRequired,
          now: controller.now,
          retryIn: controller.retryIn,
          onRefresh: controller.refresh,
          child: Builder(
            builder: (context) => Scaffold(
              appBar: AppBar(
                title: const Text('Synth City'),
                actions: [
                  IconButton(
                    tooltip: 'Teams',
                    icon: const Icon(Icons.groups_outlined),
                    onPressed:
                        controller.status == OverviewStatus.signInRequired
                        ? null
                        : openTeams,
                  ),
                  IconButton(
                    tooltip: 'Change controller',
                    icon: const Icon(Icons.dns_outlined),
                    onPressed: () => changeController(context),
                  ),
                  IconButton(
                    tooltip: 'Refresh overview',
                    icon: const Icon(Icons.refresh),
                    onPressed: controller.canRefresh && wait == Duration.zero
                        ? () => VisibleRefresh.manual(context)
                        : null,
                  ),
                ],
              ),
              body: SafeArea(
                child: Align(
                  alignment: Alignment.topCenter,
                  child: ConstrainedBox(
                    constraints: const BoxConstraints(maxWidth: 640),
                    child: RefreshIndicator(
                      onRefresh: () => VisibleRefresh.manual(context),
                      child: ListView(
                        physics: const AlwaysScrollableScrollPhysics(),
                        padding: const EdgeInsets.fromLTRB(20, 12, 20, 32),
                        children: [
                          Semantics(
                            header: true,
                            child: Text(
                              'Factory overview',
                              style: type.headlineMedium,
                            ),
                          ),
                          const SizedBox(height: 4),
                          Text(
                            controller.origin.toString(),
                            style: type.bodyMedium,
                          ),
                          const SizedBox(height: 12),
                          Align(
                            alignment: AlignmentDirectional.centerStart,
                            child: OutlinedButton.icon(
                              onPressed: signInRequired ? null : openCampaigns,
                              icon: const Icon(Icons.flag_outlined),
                              label: const Text('Campaigns'),
                            ),
                          ),
                          const SizedBox(height: 24),
                          if (wait > Duration.zero && !signInRequired)
                            Text(
                              'Rate limited · retry after ${localStamp(controller.now().add(wait))} (local)',
                            ),
                          if (observation != null) ...[
                            _ReadStatus(controller: controller),
                            const SizedBox(height: 24),
                            _Counts(
                              counts: observation.counts,
                              openWork: openWork,
                            ),
                          ] else if (controller.status ==
                              OverviewStatus.loading)
                            const LinearProgressIndicator(
                              semanticsLabel: 'Reading overview',
                            )
                          else if (controller.status ==
                              OverviewStatus.signInRequired)
                            const _Message(
                              title: 'Sign-in required',
                              message:
                                  'This controller requires authentication. Choose a disposable controller without sign-in to use this prototype.',
                            )
                          else
                            const _Message(
                              title: 'Overview unavailable',
                              message:
                                  'No observation has been received. Check the controller address and connection, then refresh.',
                            ),
                        ],
                      ),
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
}

class _Message extends StatelessWidget {
  const _Message({required this.title, required this.message});
  final String title;
  final String message;

  @override
  Widget build(BuildContext context) => Semantics(
    liveRegion: true,
    child: Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text(title, style: Theme.of(context).textTheme.titleLarge),
        const SizedBox(height: 8),
        Text(message, style: Theme.of(context).textTheme.bodyLarge),
      ],
    ),
  );
}

class _ReadStatus extends StatelessWidget {
  const _ReadStatus({required this.controller});
  final OverviewController controller;

  @override
  Widget build(BuildContext context) {
    final stale = controller.status == OverviewStatus.stale;
    final theme = Theme.of(context);
    final colors = theme.colorScheme;
    final roles = BlueHourRoles.of(context);
    final observed = controller.observation!.generatedAt;
    final age = controller.now().difference(observed);
    final String ageLabel;
    if (age.inMinutes < 0) {
      ageLabel = 'Controller time is ahead';
    } else if (age.inMinutes == 0) {
      ageLabel = 'Observed less than a minute ago';
    } else if (age.inHours == 0) {
      ageLabel = 'Observed ${age.inMinutes} min ago';
    } else if (age.inDays == 0) {
      ageLabel = 'Observed ${age.inHours} h ago';
    } else {
      ageLabel = 'Observed ${age.inDays} d ago';
    }
    return DecoratedBox(
      decoration: BoxDecoration(
        color: stale ? colors.errorContainer : roles.accent,
        borderRadius: BorderRadius.circular(12),
      ),
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: DefaultTextStyle(
          style: theme.textTheme.bodyMedium!.copyWith(
            color: stale ? colors.onErrorContainer : roles.onAccent,
          ),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Semantics(
                liveRegion: stale,
                child: Text(
                  stale ? 'Stale · refresh failed' : ageLabel,
                  style: const TextStyle(fontWeight: FontWeight.bold),
                ),
              ),
              if (stale) Text(ageLabel),
              const SizedBox(height: 4),
              Text(
                'Last successful read: ${localStamp(controller.lastRead!)} (local)',
              ),
            ],
          ),
        ),
      ),
    );
  }
}

class _Counts extends StatelessWidget {
  const _Counts({required this.counts, required this.openWork});
  final Map<String, int> counts;

  final ValueChanged<String> openWork;

  @override
  Widget build(BuildContext context) {
    final type = Theme.of(context).textTheme;
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        ListTile(
          contentPadding: EdgeInsets.zero,
          title: Text(
            'Work items · ${counts['total']}',
            style: type.titleLarge,
          ),
          trailing: const Icon(Icons.chevron_right),
          onTap: () => openWork('all'),
        ),
        const SizedBox(height: 10),
        for (final entry in workCategoryLabels.entries.where(
          (e) => counts.containsKey(e.key),
        )) ...[
          const Divider(height: 1),
          ListTile(
            contentPadding: EdgeInsets.zero,
            title: Text(entry.value),
            trailing: Row(
              mainAxisSize: MainAxisSize.min,
              children: [
                _CategoryCount(category: entry.key, count: counts[entry.key]!),
                const SizedBox(width: 8),
                const Icon(Icons.chevron_right),
              ],
            ),
            onTap: () => openWork(entry.key),
          ),
        ],
      ],
    );
  }
}

class _CategoryCount extends StatelessWidget {
  const _CategoryCount({required this.category, required this.count});

  final String category;
  final int count;

  @override
  Widget build(BuildContext context) {
    final roles = BlueHourRoles.of(context);
    final status = count > 0 ? roles.workCategory(category) : null;
    return Container(
      constraints: const BoxConstraints(minWidth: 32),
      padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 2),
      decoration: BoxDecoration(
        color: status?.fill ?? roles.accent,
        borderRadius: BorderRadius.circular(8),
      ),
      child: Text(
        '$count',
        key: ValueKey('count-$category'),
        textAlign: TextAlign.center,
        style: Theme.of(context).textTheme.titleMedium!.copyWith(
          fontFeatures: const [FontFeature.tabularFigures()],
          color: status?.ink ?? roles.onAccent,
        ),
      ),
    );
  }
}

class _OriginDialog extends StatefulWidget {
  const _OriginDialog({required this.current});
  final Uri current;
  @override
  State<_OriginDialog> createState() => _OriginDialogState();
}

class _OriginDialogState extends State<_OriginDialog> {
  late final input = TextEditingController(text: widget.current.toString());
  String? error;

  @override
  void dispose() {
    input.dispose();
    super.dispose();
  }

  void submit() {
    try {
      final origin = FactoryClient.parseOrigin(input.text.trim());
      Navigator.pop(context, origin);
    } on FormatException {
      setState(
        () => error =
            'Enter a controller origin only, without credentials, path, query or fragment.',
      );
    }
  }

  @override
  Widget build(BuildContext context) => AlertDialog(
    scrollable: true,
    title: const Text('Change controller'),
    content: Column(
      mainAxisSize: MainAxisSize.min,
      children: [
        const Text(
          'Use a disposable controller. HTTP is for the debug emulator loopback only.',
        ),
        const SizedBox(height: 16),
        TextField(
          controller: input,
          keyboardType: TextInputType.url,
          autocorrect: false,
          enableSuggestions: false,
          onSubmitted: (_) => submit(),
          decoration: InputDecoration(
            labelText: 'Controller origin',
            errorText: error,
            errorMaxLines: 5,
          ),
        ),
      ],
    ),
    actions: [
      TextButton(
        onPressed: () => Navigator.pop(context),
        child: const Text('Cancel'),
      ),
      FilledButton(onPressed: submit, child: const Text('Connect')),
    ],
  );
}
