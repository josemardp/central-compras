# STATUS: Central de Compras (Motor Público)

Atualizado em 18/12/2026. Separação do motor e dos dados em 11/12/2026 (`T-CP-01`, D-021).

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
- **S02-R8 (correção do parecer da S02-R7) executada em 22/12/2026, aguarda revisão independente.** Ramo `s02-r8`, fora da main. A entrega é reconferida dentro do canal, com a trava do envio, no ponto do disparo; sem fila ou equivalências verificáveis nada é disparado; o fechamento respeita a prova única; falha de gravação desfaz a transação. Tudo em simulação: 323 testes nos 11 módulos e 1.412 na suíte completa, só com os 13 erros históricos de `git show`. Relatório em `dados/STATUS.md`.
- **S02-R7 executada em 18/12/2026, aguarda revisão independente.** Ramo `s02-r7`, fora da main. Elimina os cinco impedimentos apontados na revisão independente da S02-R6 e cobre as cinco mutações sobreviventes: exclusão mútua entre threads e processos (`exclusao_estado`) sobre diário e fila sem cobrir espera de rede, leitura unificada em `_levantar`, transação única com CAS em `_organizar`, preservação da origem da prova (`herdado_de`, `item_fila`, `origem_prova`) nas três testemunhas e na reconciliação, falha fechada diante de erro SQLite em `adotar_legado`/`_equivalentes`, proteção contra dois `enviado` no fechamento e diagnóstico `erro_servico` em `ack < 0` sem reenvio automático. Tudo em simulação (290 testes nos 10 módulos e 1.379 na suíte completa com 0 falhas e apenas os 13 erros históricos de `git show`). Relatório em `dados/STATUS.md`.
- **S02-R6 revisada em 18/12/2026 pelo Codex e pelo Antigravity. Correção necessária.** Confirmados cinco impedimentos (corrida entre leituras de `_levantar`, perda da origem em reconciliação sem id de mensagem, `sqlite3.Error` engolido por `adotar_legado`, queda/corrida gerando dois `enviado` ou descartando o dono da prova, e `envio.herdar` sobrescrevendo confirmação concorrente) e cinco lacunas em mutações.
- **S02-R6 (histórico), executada em 15/12/2026.** Ramo `s02-r6`, fora da main. Corrige os defeitos C1 a C4 da revisão da S02-R5 (Antigravity): a prova passa para a entrega antes de qualquer outra gravação e é relida (erro no diário bloqueia sem mudar nada), as provas distintas são contadas antes de qualquer cópia ou descarte (duas ou mais bloqueiam, inclusive sem item antigo), o item já enviado e depois quem tinha a prova respondem pela entrega, uma prova registrada nunca é sobrescrita, a cópia descartada só absorve um novo `[duplicado]` e a leitura prévia ignora mensagem com erro no serviço e não descarta conteúdo sem aceite. Também `[duplicado]` fora das falhas da latência e vaga devolvida no despacho. Tudo em simulação. Relatório em `dados/STATUS.md`.
- **S02-R5 revisada em 15/12/2026 pelo Antigravity. Correção necessária** (defeitos C1 a C4).
- **S02-R5 (histórico), executada em 15/12/2026.** Ramo `s02-r5`, fora da main. Corrige os achados B1 a B6 da revisão da S02-R4: o dono da entrega é escolhido contando a prova entre todos os itens (adotados, antigos e o diário das chaves equivalentes), a equivalência `alerta:`/`candidato:` consulta o diário mesmo sem item na fila, a leitura prévia olha todos os chats próprios e nunca confunde falha com chat vazio, a herança é seguida em qualquer número de saltos, a contestação não é apagada na compactação e a revalidação grava a conta, e `[duplicado]` deixa de contar como falha. Tudo em simulação. Relatório em `dados/STATUS.md`.
- **S02-R4 revisada em 15/12/2026. Correção necessária** (achados B1 a B6).
- **S02-R4 (histórico), executada em 15/12/2026.** Ramo `s02-r4`, fora da main. Corrige os achados A1 a A9 da revisão da S02-R3: uma identidade só para o mesmo alerta (`alerta:` e `candidato:`), conta lida da configuração sem importar o canal, confirmação contestada ao vivo (troca de lid) que nenhuma rota offline desfaz, diário consultado antes de revalidar alerta vencido, as três testemunhas lidas juntas, prazo esgotado na posse, na trava ou na preparação sem gastar tentativa, enfileirar condicionado ao estado, ponte JS mais estrita e reparo do esquema que restaura identidades. Duas decisões do Josemar (15/12): o canal lê o chat próprio antes de cada disparo novo e não repete conteúdo que já está lá; cópia de item antigo repetido é descartada. Verificação real sem envio no WhatsApp das IAs: o id do chat próprio termina em `_out` (causa provável das falhas da operação desde 13/12), `isAuthenticated()` é booleano e a leitura prévia funciona. Relatório em `dados/STATUS.md`.
- **S02-R3 revisada em 14/12/2026 pelo Codex. Correção necessária.** Duplicação de alerta legado (`alerta:` contra `candidato:`), rebaixamento de entrega confirmada fora do canal e promoção offline que desfazia o bloqueio por lid, entre outros.
- **S02-R3 (histórico), executada em 14/12/2026.** Ramo `s02-r3`, fora da main. Identidade da entrega nos dois sentidos, prova só com conta e destino compatíveis, ponte JS que confere origem, sessão e conta depois de cada espera, diário com três testemunhas, gravações da fila condicionadas ao estado lido, prazo que não gasta tentativa e migração do banco em uma transação só. Tudo em simulação, nada testado no WhatsApp real. Relatório em `dados/STATUS.md`.
- **S02-R2 (histórico).** Corrigidos, em simulação, os casos do parecer: identidade estável da entrega da origem à fila, resposta do disparo fora do contrato tratada como incerta, id da mensagem conferido no disparo e na leitura, origem e sessão da aba, titular da posse, reconciliação sob a trava do envio e prazo no ponto do disparo. O banco ganha a migração 5 (coluna `entrega`, aditiva e reversível, testada só em cópia sintética). Nada foi testado no WhatsApp real. Relatório em `dados/STATUS.md`.

## Pendências

- [x] S01. Diagnóstico reproduzido e correção S01-R1 validada em 13/12/2026.
- [x] S02-R1. Revisão independente concluída em 13/12/2026.
- [x] S02-R2. Executada em 13/12/2026.
- [x] S02-R2. Revisão do Codex em 14/12/2026: correção necessária.
- [x] S02-R3. Executada em 14/12/2026 no ramo `s02-r3`.
- [x] S02-R3. Revisão do Codex em 14/12/2026: correção necessária.
- [x] S02-R4. Executada em 15/12/2026 no ramo `s02-r4`.
- [x] S02-R4. Revisão independente em 15/12/2026: correção necessária.
- [x] S02-R5. Executada em 15/12/2026 no ramo `s02-r5`.
- [x] S02-R5. Revisão independente em 15/12/2026 (Antigravity): correção necessária.
- [x] S02-R6. Executada em 15/12/2026 no ramo `s02-r6`.
- [x] S02-R6. Revisão independente em 18/12/2026 (Codex e Antigravity): correção necessária.
- [x] S02-R7. Executada em 18/12/2026 no ramo `s02-r7`.
- [x] S02-R7. Revisão independente em 19/12/2026: correção necessária.
- [x] S02-R8. Executada em 22/12/2026 no ramo `s02-r8`.
- [ ] S02-R8. Revisão independente antes de homologar. Não avançar para a S03.
- [ ] S03. Após aprovação da S02, corrigir a janela e a revalidação da fila.
- [ ] S04 a S08. Implementar a busca e a decisão por alvo, revisar fontes e medir cadência.
- [ ] S09 a S12. Ensaiar, observar em sombra, auditar, homologar por fonte e provar expansão.
- [ ] L1 e L2. Verificar com lives reais as capacidades permitidas e testar somente as demonstradas.

- [ ] `T-CP-02`: eliminar cópias antigas de `motor.py` nos snapshots dentro de `dados/projetos/` (trocar por referência de commit/hash).
- [ ] `T-CP-05` / `T-CP-06`: modularizar `scripts/central_compras.py` e configurar CI sem rede.
