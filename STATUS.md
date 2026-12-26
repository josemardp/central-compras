# STATUS: Central de Compras (Motor Público)

Atualizado em 26/12/2026. Separação do motor e dos dados em 11/12/2026 (`T-CP-01`, D-021).

- **26/12/2026:** adicionada a categoria `air_fryer` em `config/categorias.yaml` (atributos obrigatórios e gate com nota mínima ajustada 4.3, mínimo 100 avaliações e garantia nacional; 27 testes de `test_templates`, `test_spec_comparison` e `test_decision_engine` aprovados).
- **Arquitetura separada:** este repositório (`josemardp/central-compras`, público) mantém apenas o motor determinístico (`scripts/`, `radar/`, `tests/`, `templates/`, `config/` padrão, `skills/` e `docs/`).
- **Dados privados:** os processos de compras pessoais (`projetos/`, `produtos/`, `dashboard/`, `vereditos/`, `base-conhecimento/`, `STATUS.md` e `config/perfil.yaml` real) vivem no repositório privado `josemardp/central-compras-dados`, clonado localmente em `dados/` (ignorado pelo Git deste motor).
- **Casa empresarial:** as compras da Esdra Cosméticos usam `--base C:\projetos\central-ec\compras` (`CENTRAL_COMPRAS_BASE`).
- **Resolução padrão:** quando `--base` / `CENTRAL_COMPRAS_BASE` não são informados e `dados/` existe no disco, `scripts/central_compras.py` aponta automaticamente para `dados/`.

## Radar de ofertas em várias fontes

- **23/12/2026. Radar DESLIGADO a pedido do Josemar. Só roda quando ele pedir.** Trava em `config/radar_maquina.yaml` (`maquina_oficial: DESLIGADO`) e `habilitada: false` na varredura e no Promobit. No notebook LAPTOP-3NSQG27T a tarefa "Central Compras - Radar Varredura" foi desativada com permissão de administrador (conferido em 23/12). Para religar de vez, também é preciso `Enable-ScheduledTask`.
- **Rodada sob demanda:** trocar antes a lista de produtos, definir `CENTRAL_COMPRAS_FORCAR_MAQUINA=1` só naquele comando, rodar `python -m radar varrer --sem-enviar` e mandar o relatório para o e-mail do Josemar pelo conector do Gmail. O Radar não envia e-mail sozinho. Nada vai por WhatsApp.
- **22/12/2026, tarde.** Rastreador de ar-condicionado desligado: compra feita. O agendamento `relatorios` ficou com `habilitada: false`. Nas outras máquinas, rodar `python -m radar agendar --aplicar --job relatorios` depois do `git pull`. A varredura geral continua.
- **22/12/2026.** Agendamentos sem envio por WhatsApp. Em `config/radar_jobs.yaml`, o rastreador de ar-condicionado preserva o relatório local de 12.000 BTU. As varreduras usam `--sem-enviar` para registrar ofertas sem entregar alertas nem reenviar a fila. O Agendador continua chamando os mesmos jobs. O desligamento dos alertas locais é por máquina (`python -m radar ativacao --desligar`).
- Validação de 22/12 em cópia dos arquivos versionados: passaram os 475 testes de `test_radar*.py` e os 10 de `test_secret_scan.py`. O teste da tarefa do Promobit agora exige a opção de coleta sem envio. As três linhas de comando foram verificadas com execução simulada.

### Pendências de validação

- [ ] Resolver separadamente os testes de migração que dependem de revisões anteriores à separação dos repositórios e a varredura de segredos que inclui a pasta privada ignorada. A suíte geral na cópia de trabalho ainda apresenta falhas.

### Histórico do Radar

- [Plano de implementação](docs/ecossistema/19-plano-radar-multifonte.md) registrado no [PRD, seção 9.1](docs/central-compras-prd-v2.md). A seção 7.1 organiza S01 a S12 e a trilha de lives L1 e L2. Código, alertas e agendamentos preservados.
- S01 aprovada após a revisão da S01-R1.
- S02 revisada em 13/12/2026 pelo Codex: correção necessária.
- S02-R1, S02-R2 e S02-R3 revisadas pelo Codex (13 e 14/12/2026): correção necessária em cada uma. O código dessas etapas ficou em ramos próprios, fora da main, por decisão do Josemar (14/12): um `git pull` na operação não leva código sem revisão.
- **S02-R6 executada em 15/12/2026 no ramo `s02-r6`, aguarda revisão independente.** Corrige os defeitos C1 a C4 da revisão da S02-R5. Tudo em simulação. Relatório e prompt de revisão em `dados/STATUS.md`.
- **S02-R5 executada e revisada em 15/12/2026 (ramo `s02-r5`): correção necessária.** O Antigravity reproduziu quatro defeitos: perda de prova quando o diário falha no meio da adoção, dois itens enviados para uma mesma prova, falha comum engolida por cópia descartada e mensagem com erro no serviço tratada como já entregue.
- **S02-R4 executada e revisada em 15/12/2026 (ramo `s02-r4`): correção necessária.** Corrige os achados da S02-R3 e aplica duas decisões do Josemar: ler o chat próprio antes de cada disparo novo e descartar a cópia de item antigo repetido. Uma verificação real sem envio confirmou que o id do chat próprio termina em `_out`, o formato que o código desta main recusa. É a causa provável das falhas de envio da operação desde 13/12. Relatório e prompt de revisão em `dados/STATUS.md`.

## Pendências

- [x] S01. Diagnóstico reproduzido e correção S01-R1 validada em 13/12/2026.
- [x] S02-R1, S02-R2 e S02-R3. Executadas e revisadas (correção necessária).
- [x] S02-R4. Executada em 15/12/2026 no ramo `s02-r4`.
- [x] S02-R4. Revisão independente em 15/12/2026: correção necessária.
- [x] S02-R5. Executada em 15/12/2026 no ramo `s02-r5`.
- [x] S02-R5. Revisão independente em 15/12/2026: correção necessária.
- [x] S02-R6. Executada em 15/12/2026 no ramo `s02-r6`.
- [ ] S02-R6. Revisão independente. Não avançar para a S03.
- [ ] S03. Após aprovação da S02, corrigir a janela e a revalidação da fila.
- [ ] S04 a S08. Implementar a busca e a decisão por alvo, revisar fontes e medir cadência.
- [ ] S09 a S12. Ensaiar, observar em sombra, auditar, homologar por fonte e provar expansão.
- [ ] L1 e L2. Verificar com lives reais as capacidades permitidas e testar somente as demonstradas.

- [ ] `T-CP-02`: eliminar cópias antigas de `motor.py` nos snapshots dentro de `dados/projetos/` (trocar por referência de commit/hash).
- [ ] `T-CP-05` / `T-CP-06`: modularizar `scripts/central_compras.py` e configurar CI sem rede.
