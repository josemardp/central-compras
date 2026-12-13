# STATUS: Central de Compras (Motor Público)

Atualizado em 13/12/2026. Separação do motor e dos dados em 11/12/2026 (`T-CP-01`, D-021).

- **Arquitetura separada:** este repositório (`josemardp/central-compras`, público) mantém apenas o motor determinístico (`scripts/`, `radar/`, `tests/`, `templates/`, `config/` padrão, `skills/` e `docs/`).
- **Dados privados:** os processos de compras pessoais (`projetos/`, `produtos/`, `dashboard/`, `vereditos/`, `base-conhecimento/`, `STATUS.md` e `config/perfil.yaml` real) vivem no repositório privado `josemardp/central-compras-dados`, clonado localmente em `dados/` (ignorado pelo Git deste motor).
- **Casa empresarial:** as compras da Esdra Cosméticos usam `--base C:\projetos\central-ec\compras` (`CENTRAL_COMPRAS_BASE`).
- **Resolução padrão:** quando `--base` / `CENTRAL_COMPRAS_BASE` não são informados e `dados/` existe no disco, `scripts/central_compras.py` aponta automaticamente para `dados/`.

## Radar de ofertas em várias fontes

- [Plano de implementação](docs/ecossistema/19-plano-radar-multifonte.md) registrado no [PRD, seção 9.1](docs/central-compras-prd-v2.md). A seção 7.1 organiza S01 a S12 e a trilha de lives L1 e L2. Código, alertas e agendamentos preservados.
- S01 aprovada após a revisão da S01-R1.
- **S02 revisada em 13/12/2026. Correção S02-R1 necessária antes da ativação.** Os testes existentes passaram para o envio simulado, mas cenários adicionais reproduziram falhas de posse, troca de conversa, confirmação, repetição e espera antes da coleta. Não atualizar o checkout do Agendador para esta versão. Trabalhar em cópia isolada da versão remota. Parecer em `dados/STATUS.md` e instruções em `dados/docs/sprints-radar-claude.md`. Sem teste no WhatsApp real.

## Pendências

- [x] S01. Diagnóstico reproduzido e correção S01-R1 validada em 13/12/2026.
- [ ] S02-R1. Corrigir e testar os riscos de entrega e o prazo da coleta, depois submeter a nova revisão.
- [ ] S03. Após aprovação da S02, corrigir a janela e a revalidação da fila.
- [ ] S04 a S08. Implementar a busca e a decisão por alvo, revisar fontes e medir cadência.
- [ ] S09 a S12. Ensaiar, observar em sombra, auditar, homologar por fonte e provar expansão.
- [ ] L1 e L2. Verificar com lives reais as capacidades permitidas e testar somente as demonstradas.

- [ ] `T-CP-02`: eliminar cópias antigas de `motor.py` nos snapshots dentro de `dados/projetos/` (trocar por referência de commit/hash).
- [ ] `T-CP-05` / `T-CP-06`: modularizar `scripts/central_compras.py` e configurar CI sem rede.
