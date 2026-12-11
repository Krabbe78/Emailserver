# Sicherheitsrichtlinie / Security Policy

## Schwachstellen melden

Bitte melde Sicherheitslücken **nicht** öffentlich als Issue, sondern über
*GitHub › Security › Report a vulnerability* (private Meldung) oder an die Adresse aus
`/.well-known/security.txt` der jeweiligen Installation.

Bitte angeben: betroffene Komponente (MailHub / ProjektHub), Version, Schritte zur Reproduktion
und mögliche Auswirkungen.

## Ablauf (Coordinated Vulnerability Disclosure, CRA Anhang I Teil II)

| Schritt | Frist |
|---|---|
| Eingangsbestätigung | 3 Werktage |
| Erstbewertung (CVSS) | 10 Werktage |
| Behebung kritisch / hoch | 30 Tage |
| Behebung mittel / niedrig | 90 Tage |
| Veröffentlichung eines Hinweises | mit dem Fix |

Aktiv ausgenutzte Schwachstellen und schwerwiegende Sicherheitsvorfälle werden gemäß Art. 14 CRA
innerhalb von 24 Stunden (Frühwarnung) und 72 Stunden (Meldung) an das zuständige CSIRT/ENISA gemeldet.

## Unterstützte Versionen

Sicherheitsupdates gibt es für die jeweils aktuelle Hauptversion. Eine SBOM (CycloneDX) wird bei
jedem Build im CI-Lauf „ProjektHub Security“ als Artefakt erzeugt.
