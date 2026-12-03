"""Popula o banco com dados de DEMONSTRAÇÃO para a apresentação.

Cria alunos de teste, tentativas do quiz espalhadas nos últimos dias (calculadas
pela engine de verdade), quizzes abandonados, links por turma, interesses e
avaliações de fim de curso. Tudo que ele cria fica marcado para poder ser
apagado com --limpar sem tocar no resto do banco:

- usuários com e-mail no domínio DOMINIO;
- links de questionário criados pelo usuário da coordenação de demo;
- links de avaliação com turma terminando em SUFIXO_TURMA.

Uso:
    python manage.py popular_demo                # cria (por padrão, 180 tentativas)
    python manage.py popular_demo --tentativas 300 --dias 90
    python manage.py popular_demo --limpar       # apaga só o que este comando criou

Senha de todas as contas de demo: SENHA_DEMO (abaixo). Não use em produção.
"""
import random
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone

from accounts.models import Interesse, User
from accounts.servicos import registrar_interesse
from avaliacao.models import ItemDeResposta, LinkDeAvaliacao, Pergunta, RespostaDeAvaliacao
from catalogo.models import Area, Curso
from quiz.engine import recomendar
from quiz.models import InicioDeQuiz, Questao, QuestionarioLink, Resposta, Tentativa_de_resposta

DOMINIO = "demo.educmatch.test"
SENHA_DEMO = "demo-educmatch-2026"
EMAIL_COORDENACAO = f"coordenacao@{DOMINIO}"
SUFIXO_TURMA = " · demo"
MARCA = "demo"  # vai em Tentativa_de_resposta.prompt_version (o painel não usa esse campo)

NOMES = [
    "Ana", "Bruno", "Carla", "Diego", "Eduarda", "Felipe", "Gabriela", "Henrique", "Isabela",
    "João", "Karina", "Lucas", "Mariana", "Nicolas", "Olívia", "Pedro", "Rafaela", "Samuel",
    "Thaís", "Vinícius", "Yasmin", "Gustavo", "Larissa", "Matheus", "Beatriz", "Caio", "Letícia",
    "Rodrigo", "Júlia", "Enzo", "Lívia", "Arthur", "Sofia", "Davi", "Manuela", "Heitor",
]
SOBRENOMES = ["Silva", "Santos", "Oliveira", "Souza", "Lima", "Pereira", "Costa", "Almeida", "Ferreira", "Rodrigues"]

TURMAS_QUIZ = ["9º ano A · Manhã", "9º ano B · Tarde", "1º EM · Noite", "Feira de profissões"]

COMENTARIOS = [
    "Mais aulas práticas no laboratório.",
    "Os equipamentos poderiam ser mais novos.",
    "Gostei muito do instrutor, explicava com paciência.",
    "A carga horária ficou curta para o conteúdo.",
    "Poderia ter visita técnica a empresas da região.",
    "Material de apoio digital ajudaria a revisar em casa.",
    "Horário da noite é cansativo, mas valeu a pena.",
    "Mais exercícios parecidos com o dia a dia do trabalho.",
    "Nada a melhorar, curso excelente.",
    "Ar-condicionado da sala não funcionava direito.",
]


class Command(BaseCommand):
    help = "Popula o banco com alunos, tentativas, interesses e avaliações de demonstração."

    def add_arguments(self, parser):
        parser.add_argument("--tentativas", type=int, default=180)
        parser.add_argument("--dias", type=int, default=60, help="Espalha as tentativas nos últimos N dias.")
        parser.add_argument("--semente", type=int, default=2026, help="Semente do sorteio (mesma semente, mesmos dados).")
        parser.add_argument("--limpar", action="store_true", help="Apaga só os dados de demo e sai.")

    def handle(self, *args, tentativas, dias, semente, limpar, **options):
        if limpar:
            self._limpar()
            return
        if User.objects.filter(email__endswith=f"@{DOMINIO}").exists():
            self.stdout.write(self.style.WARNING(
                "Já existem dados de demo. Rode com --limpar antes para recriar."
            ))
            return

        self.rng = random.Random(semente)
        self.agora = timezone.localtime()  # horário de aula no fuso da escola, não em UTC
        self.dias = dias
        self.questoes = list(Questao.objects.filter(is_active=True).prefetch_related("alternativas__pesos__area"))
        if not self.questoes:
            self.stderr.write("Sem questões ativas. Rode `python manage.py seed` antes.")
            return
        self.areas = list(Area.objects.filter(is_active=True).values_list("slug", flat=True))

        with transaction.atomic():
            coordenacao, alunos = self._usuarios()
            links = self._links_do_quiz(coordenacao)
            criadas = self._tentativas(tentativas, alunos, links)
            abandonos = self._abandonos(criadas, links)
            interesses = self._interesses(criadas)
            n_links_av, n_resp = self._avaliacoes(coordenacao)

        self.stdout.write(self.style.SUCCESS(
            f"Demo pronta: {len(alunos)} alunos, {len(criadas)} tentativas, {abandonos} quizzes abandonados, "
            f"{len(links)} links de turma, {interesses} interesses, {n_links_av} links de avaliação "
            f"com {n_resp} respostas."
        ))
        self.stdout.write(f"Coordenação: {EMAIL_COORDENACAO} · alunos: aluno01..aluno{len(alunos):02d}@{DOMINIO}")
        self.stdout.write("Senha: a constante SENHA_DEMO em quiz/management/commands/popular_demo.py")

    # ---------------------------------------------------------------- usuários
    def _usuarios(self):
        coordenacao = User.objects.create_user(
            email=EMAIL_COORDENACAO, password=SENHA_DEMO, username="Coordenação (demo)",
            first_name="Coordenação", is_staff=True,
        )
        alunos = []
        for i in range(1, 31):
            nome = self.rng.choice(NOMES)
            aluno = User.objects.create_user(
                email=f"aluno{i:02d}@{DOMINIO}", password=SENHA_DEMO, username=nome,
                first_name=nome, last_name=self.rng.choice(SOBRENOMES),
            )
            alunos.append(aluno)
        self._mudar_data(User, alunos, "date_joined", lambda: self._quando())
        return coordenacao, alunos

    def _links_do_quiz(self, coordenacao):
        links = []
        for i, turma in enumerate(TURMAS_QUIZ):
            link = QuestionarioLink.objects.create(criado_por=coordenacao, ativo=(i != len(TURMAS_QUIZ) - 1))
            links.append(link)
        return links

    # -------------------------------------------------------------- tentativas
    def _perfil(self):
        """Um aluno puxa para 1 ou 2 áreas; às vezes responde sem foco nenhum."""
        sorte = self.rng.random()
        if sorte < 0.15:
            return []  # indeciso: escolhe ao acaso
        return self.rng.sample(self.areas, 2 if sorte > 0.6 else 1)

    def _escolher(self, questao, foco):
        alternativas = list(questao.alternativas.all())
        if foco and self.rng.random() < 0.8:
            def peso(alt):
                return sum(p.peso for p in alt.pesos.all() if p.area.slug in foco)
            melhor = max(peso(a) for a in alternativas)
            if melhor > 0:
                return self.rng.choice([a for a in alternativas if peso(a) == melhor])
        return self.rng.choice(alternativas)

    def _quando(self):
        """Um dia útil dos últimos N dias, em horário de aula; mais recente é mais provável."""
        while True:
            atras = int(self.rng.triangular(0, self.dias, 0))
            dia = self.agora - timedelta(days=atras)
            if dia.weekday() < 5 or self.rng.random() < 0.15:
                break
        hora = self.rng.choice([8, 9, 10, 13, 14, 15, 19, 20])
        momento = dia.replace(hour=hora, minute=self.rng.randint(0, 59), second=self.rng.randint(0, 59))
        return min(momento, self.agora - timedelta(minutes=5))

    def _tentativas(self, quantidade, alunos, links):
        criadas = []
        for _ in range(quantidade):
            foco = self._perfil()
            fim = self._quando()
            duracao = timedelta(seconds=self.rng.randint(70, 420))
            usuario = self.rng.choice(alunos) if self.rng.random() < 0.45 else None
            # Todo início vai por um link de demo (o --limpar acha os inícios por ele);
            # a tentativa só fica "via link" em 40% dos casos.
            link_inicio = self.rng.choice(links)
            link = link_inicio if self.rng.random() < 0.4 else None
            nome = usuario.first_name if usuario else (self.rng.choice(NOMES) if self.rng.random() < 0.7 else "")

            tentativa = Tentativa_de_resposta.objects.create(
                user=usuario, questionario_link=link, respondido_por=nome, iniciado_em=fim - duracao,
                prompt_version=MARCA,  # sem LLM ele fica vazio; aqui marca a tentativa como demo
            )
            Resposta.objects.bulk_create([
                Resposta(tentativa=tentativa, questao=q, alternativa=self._escolher(q, foco))
                for q in self.questoes
            ])
            recomendar(tentativa)
            # Sem LLM: a ordem entregue é a da engine (igual ao entregar() com LLM_ENABLED=0).
            Tentativa_de_resposta.objects.filter(pk=tentativa.pk).update(criado_em=fim)
            InicioDeQuiz.objects.filter(
                pk=InicioDeQuiz.objects.create(questionario_link=link_inicio).pk
            ).update(criado_em=fim - duracao)
            tentativa.criado_em = fim
            criadas.append(tentativa)
        return criadas

    def _abandonos(self, criadas, links):
        """Quem começou e não terminou: dá forma à taxa de conclusão do painel."""
        n = round(len(criadas) * 0.22)
        for _ in range(n):
            # Sempre por um link de demo: InicioDeQuiz não tem outra marca, e o --limpar acha pelo link.
            inicio = InicioDeQuiz.objects.create(questionario_link=self.rng.choice(links))
            InicioDeQuiz.objects.filter(pk=inicio.pk).update(criado_em=self._quando())
        return n

    # --------------------------------------------------------------- interesse
    def _interesses(self, criadas):
        total = 0
        for tentativa in criadas:
            if not tentativa.user or self.rng.random() > 0.55:
                continue
            recs = list(tentativa.recomendacoes.select_related("curso").order_by("rank_final"))
            # Quase sempre o 1º colocado; às vezes também um dos outros.
            escolhidos = [recs[0].curso] if self.rng.random() < 0.75 else [self.rng.choice(recs).curso]
            if self.rng.random() < 0.3:
                escolhidos.append(self.rng.choice(recs[1:]).curso)
            for curso in escolhidos:
                interesse, criado = registrar_interesse(tentativa.user, curso, tentativa)
                if not criado:
                    continue
                total += 1
                status = self.rng.choices(
                    ["interessado", "contatado", "descartado", "removido"], weights=[60, 25, 8, 7]
                )[0]
                Interesse.objects.filter(pk=interesse.pk).update(
                    status=status,
                    criado_em=tentativa.criado_em + timedelta(minutes=self.rng.randint(1, 30)),
                    nota="Ligou para a secretaria pedindo a data da próxima turma." if status == "contatado" else "",
                )
        return total

    # --------------------------------------------------------------- avaliação
    def _avaliacoes(self, coordenacao):
        perguntas = list(Pergunta.objects.filter(ativa=True))
        if not perguntas:
            self.stdout.write(self.style.WARNING("Sem perguntas de avaliação: rode `seed_avaliacao`."))
            return 0, 0
        # Os cursos mais recomendados, para a avaliação conversar com o resto do painel.
        cursos = list(
            Curso.objects.filter(is_active=True, nivel="livre")
            .annotate(n=Count("recomendacoes", filter=Q(recomendacoes__rank_final=1)))
            .order_by("-n", "nome_curso")[:10]
        )
        self.rng.shuffle(cursos)
        turmas = ["2026/1 · Noite", "2026/2 · Manhã", "2026/2 · Noite", "2026/2 · Sábado"]
        n_links = n_resp = 0
        for i, curso in enumerate(cursos[:7]):
            # Cada curso tem a sua "nota de fundo". Quase todos bem avaliados; o último, mais
            # fraco, para o painel ter contraste (e a demo ter o que comentar).
            qualidade = self.rng.uniform(0.82, 0.97) if i < 6 else 0.62
            link = LinkDeAvaliacao.objects.create(
                curso=curso, turma=turmas[i % len(turmas)] + SUFIXO_TURMA,
                criado_por=coordenacao, ativo=i < 5,
            )
            n_links += 1
            for _ in range(self.rng.randint(8, 20)):
                resposta = RespostaDeAvaliacao.objects.create(link=link)
                RespostaDeAvaliacao.objects.filter(pk=resposta.pk).update(
                    respondido_em=(self.agora - timedelta(days=self.rng.randint(0, 25))).date()
                )
                itens = [self._item(resposta, p, qualidade) for p in perguntas]
                ItemDeResposta.objects.bulk_create([i for i in itens if i])
                n_resp += 1
        return n_links, n_resp

    def _item(self, resposta, pergunta, qualidade):
        q = min(1.0, max(0.0, self.rng.gauss(qualidade, 0.1)))
        if pergunta.tipo == "nps":
            return ItemDeResposta(resposta=resposta, pergunta=pergunta, numero=round(q * 10))
        if pergunta.tipo == "escala":
            return ItemDeResposta(resposta=resposta, pergunta=pergunta, numero=max(1, round(1 + q * 4)))
        if pergunta.tipo == "escolha":
            opcoes = pergunta.opcoes or [""]
            pesos = [q * 6, 3, (1 - q) * 3, 1][: len(opcoes)]
            return ItemDeResposta(resposta=resposta, pergunta=pergunta, texto=self.rng.choices(opcoes, weights=pesos)[0])
        if pergunta.tipo == "texto":
            if not pergunta.obrigatoria and self.rng.random() < 0.5:
                return None
            return ItemDeResposta(resposta=resposta, pergunta=pergunta, texto=self.rng.choice(COMENTARIOS))
        return None

    # ----------------------------------------------------------------- apoio
    @staticmethod
    def _mudar_data(model, objetos, campo, gerar):
        for obj in objetos:
            model.objects.filter(pk=obj.pk).update(**{campo: gerar()})

    @transaction.atomic
    def _limpar(self):
        usuarios = User.objects.filter(email__endswith=f"@{DOMINIO}")
        links_av = LinkDeAvaliacao.objects.filter(turma__endswith=SUFIXO_TURMA)
        links_quiz = QuestionarioLink.objects.filter(criado_por__in=usuarios)
        tentativas = Tentativa_de_resposta.objects.filter(prompt_version=MARCA)
        n_tent = tentativas.count()
        Interesse.objects.filter(usuario__in=usuarios).delete()
        tentativas.delete()
        InicioDeQuiz.objects.filter(questionario_link__in=links_quiz).delete()
        ItemDeResposta.objects.filter(resposta__link__in=links_av).delete()
        RespostaDeAvaliacao.objects.filter(link__in=links_av).delete()
        n_av = links_av.count()
        links_av.delete()
        links_quiz.delete()
        n_users = usuarios.count()
        usuarios.delete()
        self.stdout.write(self.style.SUCCESS(
            f"Removidos: {n_users} usuários de demo, {n_tent} tentativas marcadas, {n_av} links de avaliação."
        ))
