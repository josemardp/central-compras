# STATUS: Central de Compras (Motor Público)

Atualizado em 13/12/2026. Separação do motor e dos dados em 11/12/2026 (`T-CP-01`, D-021).

- **Arquitetura separada:** este repositório (`josemardp/central-compras`, público) mantém apenas o motor determinístico (`scripts/`, `radar/`, `tests/`, `templates/`, `config/` padrão, `skills/` e `docs/`).
- **Dados privados:** os processos de compras pessoais (`projetos/`, `produtos/`, `dashboard/`, `vereditos/`, `base-conhecimento/`, `STATUS.md` e `config/perfil.yaml` real) vivem no repositório privado `josemardp/central-compras-dados`, clonado localmente em `dados/` (ignorado pelo Git deste motor).
- **Casa empresarial:** as compras da Esdra Cosméticos usam `--base C:\projetos\central-ec\compras` (`CENTRAL_COMPRAS_BASE`).
- **Resolução padrão:** quando `--base` / `CENTRAL_COMPRAS_BASE` não são informados e `dados/` existe no disco, `scripts/central_compras.py` aponta automaticamente para `dados/`.

## Radar de ofertas em várias fontes

- [Plano de implementação](docs/ecossistema/19-plano-radar-multifonte.md) registrado no [PRD, seção 9.1](docs/central-compras-prd-v2.md). A seção 7.1 organiza S01 a S12 e a trilha de lives L1 e L2. Código, alertas e agendamentos preservados.
- S01 aprovada após a revisão da S01-R1.
- S02 revisada em 13/12/2026 pelo Codex: correção necessária.
- **S02-R1 executada, aguarda revisão do Codex.** O envio ao WhatsApp passou a ser um disparo da wa-js amarrado ao id exato do chat próprio, sem teclado, foco ou caixa de texto, conferido na página no mesmo instante do disparo. A posse da aba ficou obrigatória e vale só para a execução que a pegou. O diário de envio guarda uma referência mínima da mensagem e não expira: o que ficou incerto só se resolve pela leitura do canal (`python -m radar envio-reconciliar`, que nunca envia). Na varredura, a coleta vem antes de qualquer envio, e o envio cabe no limite do passo. Testes com página, relógio e transporte simulados; **sem teste no WhatsApp real**. **Não ativar:** o checkout do Agendador continua no código anterior até a aprovação e a decisão do Josemar. Detalhes em `dados/STATUS.md`.

## Pendências

- [x] S01. Diagnóstico reproduzido e correção S01-R1 validada em 13/12/2026.
- [ ] S02-R1. Executada em 13/12/2026; aguarda revisão do Codex. Não ativar nem iniciar a S03 antes disso.
- [ ] S03. Após aprovação da S02, corrigir a janela e a revalidação da fila.
- [ ] S04 a S08. Implementar a busca e a decisão por alvo, revisar fontes e medir cadência.
- [ ] S09 a S12. Ensaiar, observar em sombra, auditar, homologar por fonte e provar expansão.
- [ ] L1 e L2. Verificar com lives reais as capacidades permitidas e testar somente as demonstradas.

- [ ] `T-CP-02`: eliminar cópias antigas de `motor.py` nos snapshots dentro de `dados/projetos/` (trocar por referência de commit/hash).
- [ ] `T-CP-05` / `T-CP-06`: modularizar `scripts/central_compras.py` e configurar CI sem rede.
