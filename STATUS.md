# STATUS: Central de Compras (Motor Público)

Atualizado em 13/12/2026. Separação do motor e dos dados em 11/12/2026 (`T-CP-01`, D-021).

- **Arquitetura separada:** este repositório (`josemardp/central-compras`, público) mantém apenas o motor determinístico (`scripts/`, `radar/`, `tests/`, `templates/`, `config/` padrão, `skills/` e `docs/`).
- **Dados privados:** os processos de compras pessoais (`projetos/`, `produtos/`, `dashboard/`, `vereditos/`, `base-conhecimento/`, `STATUS.md` e `config/perfil.yaml` real) vivem no repositório privado `josemardp/central-compras-dados`, clonado localmente em `dados/` (ignorado pelo Git deste motor).
- **Casa empresarial:** as compras da Esdra Cosméticos usam `--base C:\projetos\central-ec\compras` (`CENTRAL_COMPRAS_BASE`).
- **Resolução padrão:** quando `--base` / `CENTRAL_COMPRAS_BASE` não são informados e `dados/` existe no disco, `scripts/central_compras.py` aponta automaticamente para `dados/`.

## Radar de ofertas em várias fontes

- [Plano de implementação](docs/ecossistema/19-plano-radar-multifonte.md) registrado no [PRD, seção 9.1](docs/central-compras-prd-v2.md). Só planejamento. Código, alertas e agendamentos preservados. Parâmetros e linha de base do primeiro caso em `dados/STATUS.md`, no repositório privado.

## Pendências

- [ ] Radar A e B. Reproduzir falhas do envio compartilhado, testar a janela que cruza a meia-noite e medir a cobertura por canal. Começar com transporte falso e banco temporário.
- [ ] Radar C a G. Implementar preço-alvo em sombra, validar Pelando e Telegram, homologar e testar a segunda categoria conforme os critérios do plano.
- [ ] Radar L. Em paralelo, verificar com lives reais quais informações podem ser acompanhadas com permissão e em tempo útil.

- [ ] `T-CP-02`: eliminar cópias antigas de `motor.py` nos snapshots dentro de `dados/projetos/` (trocar por referência de commit/hash).
- [ ] `T-CP-05` / `T-CP-06`: modularizar `scripts/central_compras.py` e configurar CI sem rede.
