import 'package:flutter/material.dart';

import 'app_version.g.dart';
import 'read_components.dart';

class SquareMark extends StatelessWidget {
  const SquareMark({super.key, this.size = 32});

  final double size;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final mark = Image.asset(
      'assets/brand/synth_city_mark.png',
      width: size,
      height: size,
      excludeFromSemantics: true,
    );
    if (theme.brightness == Brightness.light) return mark;
    return DecoratedBox(
      decoration: BoxDecoration(
        borderRadius: BorderRadius.circular(size / 5),
        border: Border.all(color: theme.colorScheme.outline),
      ),
      position: DecorationPosition.foreground,
      child: mark,
    );
  }
}

class CompactLogo extends StatelessWidget {
  const CompactLogo({super.key, this.width = 168});

  final double width;

  @override
  Widget build(BuildContext context) {
    final dark = Theme.of(context).brightness == Brightness.dark;
    return Image.asset(
      'assets/brand/albiex-logo-compact${dark ? '-dark' : ''}.png',
      width: width,
      height: width * 51 / 224,
      fit: BoxFit.contain,
      semanticLabel: 'Albiex Synth City',
    );
  }
}

class FactoryIdentity extends StatelessWidget {
  const FactoryIdentity({
    super.key,
    required this.origin,
    required this.name,
    this.inToolbar = false,
  });

  final Uri origin;
  final String? name;
  final bool inToolbar;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final url = origin.origin;
    return Column(
      mainAxisSize: MainAxisSize.min,
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        if (name != null && name != url)
          Text(
            name!,
            maxLines: inToolbar ? 1 : null,
            overflow: inToolbar ? TextOverflow.ellipsis : null,
            style: theme.textTheme.titleLarge,
          ),
        Text(
          url,
          maxLines: inToolbar ? 1 : null,
          overflow: inToolbar ? TextOverflow.ellipsis : null,
          style: theme.textTheme.bodyMedium!.copyWith(
            color: theme.colorScheme.onSurfaceVariant,
          ),
        ),
      ],
    );
  }
}

class AboutScreen extends StatelessWidget {
  const AboutScreen({
    required this.origin,
    this.factoryName,
    this.controllerVersion = 'Unknown',
    super.key,
  });

  final Uri origin;
  final String? factoryName;
  final String controllerVersion;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final text = theme.textTheme;
    return Scaffold(
      appBar: AppBar(title: const Text('About')),
      body: SafeArea(
        child: Align(
          alignment: Alignment.topCenter,
          child: ConstrainedBox(
            constraints: const BoxConstraints(maxWidth: 640),
            child: SingleChildScrollView(
              padding: const EdgeInsets.fromLTRB(20, 20, 20, 24),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  const Align(
                    alignment: AlignmentDirectional.centerStart,
                    child: CompactLogo(width: 224),
                  ),
                  const SizedBox(height: 8),
                  Text(
                    'App version $appVersion',
                    style: text.labelLarge!.copyWith(
                      color: theme.colorScheme.onSurfaceVariant,
                    ),
                  ),
                  const SizedBox(height: 4),
                  Text(
                    'Controller version $controllerVersion',
                    style: text.labelLarge!.copyWith(
                      color: theme.colorScheme.onSurfaceVariant,
                    ),
                  ),
                  const SizedBox(height: 28),
                  Semantics(
                    header: true,
                    child: Text(
                      'Read-only by default',
                      style: text.headlineSmall,
                    ),
                  ),
                  const SizedBox(height: 8),
                  Text(
                    'View work, teams and campaigns. Only your Supervisor can be controlled, and only if you allow it at sign-in.',
                    style: text.bodyLarge,
                  ),
                  const SizedBox(height: 20),
                  ReadCard(
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Semantics(
                          header: true,
                          child: Text(
                            'Connected controller',
                            style: text.titleMedium,
                          ),
                        ),
                        const SizedBox(height: 6),
                        FactoryIdentity(origin: origin, name: factoryName),
                      ],
                    ),
                  ),
                ],
              ),
            ),
          ),
        ),
      ),
    );
  }
}
