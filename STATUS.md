# STATUS: Central de Compras (Motor Público)

Atualizado em 14/12/2026. Separação do motor e dos dados em 11/12/2026 (`T-CP-01`, D-021).

- **Arquitetura separada:** este repositório (`josemardp/central-compras`, público) mantém apenas o motor determinístico (`scripts/`, `radar/`, `tests/`, `templates/`, `config/` padrão, `skills/` e `docs/`).
- **Dados privados:** os processos de compras pessoais (`projetos/`, `produtos/`, `dashboard/`, `vereditos/`, `base-conhecimento/`, `STATUS.md` e `config/perfil.yaml` real) vivem no repositório privado `josemardp/central-compras-dados`, clonado localmente em `dados/` (ignorado pelo Git deste motor).
- **Casa empresarial:** as compras da Esdra Cosméticos usam `--base C:\projetos\central-ec\compras` (`CENTRAL_COMPRAS_BASE`).
- **Resolução padrão:** quando `--base` / `CENTRAL_COMPRAS_BASE` não são informados e `dados/` existe no disco, `scripts/central_compras.py` aponta automaticamente para `dados/`.

## Radar de ofertas em várias fontes

- [Plano de implementação](docs/ecossistema/19-plano-radar-multifonte.md) registrado no [PRD, seção 9.1](docs/central-compras-prd-v2.md). A seção 7.1 organiza S01 a S12 e a trilha de lives L1 e L2. Código, alertas e agendamentos preservados.
- S01 aprovada após a revisão da S01-R1.
- S02 revisada em 13/12/2026 pelo Codex: correção necessária.
- **S02-R1 revisada em 13/12/2026. Correção necessária.** A coleta precede a entrega e a ponte deixou de usar o teclado. A revisão offline reproduziu casos de duplicação, confirmação indevida e envio após o prazo. A S02 ainda não foi homologada. O checkout usado pelo Agendador já continha a revisão quando a análise começou. Detalhes e próxima etapa em `dados/STATUS.md`.
- **S02-R2 revisada em 14/12/2026 pelo Codex. Correção necessária.** A migração 5 podia travar a abertura do banco, o mesmo relatório podia sair de novo na passagem do banco antigo e a fila aceitava prova de outra conta.
- **S02-R3 executada em 14/12/2026, aguarda revisão independente do Codex.** Ramo `s02-r3`, fora da main. Identidade da entrega nos dois sentidos, prova só com conta e destino compatíveis, ponte JS que confere origem, sessão e conta depois de cada espera, diário com três testemunhas, gravações da fila condicionadas ao estado lido, prazo que não gasta tentativa e migração do banco em uma transação só. Tudo em simulação, nada testado no WhatsApp real. Relatório em `dados/STATUS.md`.
- **S02-R2 (histórico).** Corrigidos, em simulação, os casos do parecer: identidade estável da entrega da origem à fila, resposta do disparo fora do contrato tratada como incerta, id da mensagem conferido no disparo e na leitura, origem e sessão da aba, titular da posse, reconciliação sob a trava do envio e prazo no ponto do disparo. O banco ganha a migração 5 (coluna `entrega`, aditiva e reversível, testada só em cópia sintética). Nada foi testado no WhatsApp real. Relatório em `dados/STATUS.md`.

## Pendências

- [x] S01. Diagnóstico reproduzido e correção S01-R1 validada em 13/12/2026.
- [x] S02-R1. Revisão independente concluída em 13/12/2026.
- [x] S02-R2. Executada em 13/12/2026.
- [x] S02-R2. Revisão do Codex em 14/12/2026: correção necessária.
- [x] S02-R3. Executada em 14/12/2026 no ramo `s02-r3`.
- [ ] S02-R3. Revisão independente do Codex antes de homologar. Não avançar para a S03.
- [ ] S03. Após aprovação da S02, corrigir a janela e a revalidação da fila.
- [ ] S04 a S08. Implementar a busca e a decisão por alvo, revisar fontes e medir cadência.
- [ ] S09 a S12. Ensaiar, observar em sombra, auditar, homologar por fonte e provar expansão.
- [ ] L1 e L2. Verificar com lives reais as capacidades permitidas e testar somente as demonstradas.

- [ ] `T-CP-02`: eliminar cópias antigas de `motor.py` nos snapshots dentro de `dados/projetos/` (trocar por referência de commit/hash).
- [ ] `T-CP-05` / `T-CP-06`: modularizar `scripts/central_compras.py` e configurar CI sem rede.
