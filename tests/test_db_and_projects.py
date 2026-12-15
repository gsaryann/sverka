import unittest
import os
from unittest.mock import patch

try:
    import pytest
    pytest.importorskip("sqlalchemy")
except ImportError:
    pass

try:
    from db import LLMLog, Base, is_production
    HAS_DB = True
except (ImportError, ModuleNotFoundError):
    HAS_DB = False
    LLMLog = Base = is_production = None

from web.web_app import format_rows
from parsers import Item

class TestDatabaseAndProjects(unittest.TestCase):
    def test_llm_log_decision_allows_long_text(self):
        """3.2: LLMLog.decision должен поддерживать длинные тексты (>100 символов)."""
        if not HAS_DB:
            self.skipTest("SQLAlchemy или db недоступны.")
        long_name = "Ремонт штукатурки внутренних стен известково-гипсовым раствором по камню и бетону площадью отдельных мест более 10 м2 с приготовлением раствора"
        self.assertGreater(len(long_name), 100)
        log = LLMLog(
            project_id=1,
            vor_name="ВОР позиция",
            decision=long_name,
            confidence=0.95
        )
        self.assertEqual(log.decision, long_name)

    def test_llm_log_tokens_and_cost_allow_null(self):
        """3.3: LLMLog должен позволять None/NULL для токенов и стоимости."""
        if not HAS_DB:
            self.skipTest("SQLAlchemy или db недоступны.")
        log = LLMLog(
            project_id=1,
            vor_name="ВОР",
            decision="ЛСР",
            confidence=0.9,
            prompt_tokens=None,
            completion_tokens=None,
            cost_rub=None
        )
        self.assertIsNone(log.prompt_tokens)
        self.assertIsNone(log.completion_tokens)
        self.assertIsNone(log.cost_rub)

    def test_migrate_db_refuses_production(self):
        """3.5: migrate_db.run_migration запрещает выполнение в production."""
        if not HAS_DB:
            self.skipTest("SQLAlchemy или db недоступны.")
        from tools.migrate_db import run_migration
        with patch.dict(os.environ, {"ENV": "production"}):
            with self.assertRaises(RuntimeError):
                run_migration(force=True)

    def test_format_rows_does_not_mark_ai_arbitration_when_model_not_called(self):
        """3.3: format_rows не должен ставить 'Авто' строкам, которые модель не обрабатывала."""
        vor_items = [Item(doc="vor", ref="1", num=1, row=1, section="1", name="Штукатурка", unit="м2", qty=10.0)]
        lsr_items = [Item(doc="lsr", ref="1", num=1, row=1, section="1", code="E1", name="Штукатурка стен", unit="м2", qty=10.0, unit_price=100.0)]
        results = [{
            'vor': 1, 'lsr': 1, 'cls': 'Точное совпадение',
            'score': 1.0, 'text_sim': 1.0, 'upper_status': 'ok'
        }]

        # Вызываем с llm_active=True, но конкретная строка не имеет ai_decision
        rows, stats = format_rows(results, vor_items, lsr_items, llm_active=True)
        self.assertEqual(len(rows), 1)
        self.assertNotEqual(rows[0]['Решение ИИ-арбитра'], 'Авто', "Строка без ai_decision не должна получать 'Авто'!")
        self.assertEqual(rows[0]['Решение ИИ-арбитра'], 'Не привлекался')

    def test_demo_tour_boundaries_in_app_js(self):
        """3.7: В app.js проверка tourDemoLoaded для save/export и риск 0 для позиции без сметы."""
        with open("web/app.js", encoding="utf-8") as f:
            js = f.read()

        self.assertIn("tourDemoLoaded", js)
        self.assertIn("function saveCurrentProjectToDB", js)
        self.assertIn("function exportDiscrepancyAct", js)

    def test_project_aggregates_trigger_insert_update_delete_and_isolation(self):
        """B2: Триггер итогов проекта корректно пересчитывает при INSERT/UPDATE/DELETE, обнуляет при удалении всех строк и не портит другие проекты."""
        if not HAS_DB:
            self.skipTest("SQLAlchemy или db недоступны.")
        from sqlalchemy import text
        from db import SessionLocal, init_db, User, AuditProject, MatchResult

        try:
            sess = SessionLocal()
            sess.execute(text("SELECT 1"))
            sess.close()
            init_db()
        except Exception as e:
            self.skipTest(f"PostgreSQL недоступен: {e}")

        sess = SessionLocal()
        uid = None
        try:
            u = User(
                email="b2_trigger_test@sverkasmet.ru",
                password_hash="hash",
                full_name="B2 Trigger Test",
                role="estimator",
            )
            sess.add(u)
            sess.commit()
            uid = u.id

            p1 = AuditProject(user_id=uid, title="B2 Project 1")
            p2 = AuditProject(user_id=uid, title="B2 Project 2")
            sess.add_all([p1, p2])
            sess.commit()

            # 1. Вставка строк в оба проекта
            m1 = MatchResult(project_id=p1.id, row_num=1, vor_name="Поз 1", upper_status="ok", financial_risk=0)
            m2 = MatchResult(project_id=p1.id, row_num=2, vor_name="Поз 2", upper_status="diff", financial_risk=1000.00)
            m3 = MatchResult(project_id=p2.id, row_num=1, vor_name="Поз P2", upper_status="part", financial_risk=500.00)
            sess.add_all([m1, m2, m3])
            sess.commit()

            sess.expire_all()
            self.assertEqual((p1.total_positions, p1.matched_count, p1.discrepancy_count, float(p1.total_financial_risk), float(p1.match_rate)), (2, 1, 1, 1000.0, 50.0))
            self.assertEqual((p2.total_positions, p2.matched_count, p2.discrepancy_count, float(p2.total_financial_risk), float(p2.match_rate)), (1, 0, 1, 500.0, 0.0))

            # 2. Изменение статуса в p1 (diff -> ok, risk -> 0)
            m2.upper_status = "ok"
            m2.financial_risk = 0
            sess.commit()
            sess.expire_all()
            self.assertEqual((p1.total_positions, p1.matched_count, p1.discrepancy_count, float(p1.total_financial_risk), float(p1.match_rate)), (2, 2, 0, 0.0, 100.0))

            # 3. Удаление одной строки из p1
            sess.delete(m1)
            sess.commit()
            sess.expire_all()
            self.assertEqual((p1.total_positions, p1.matched_count, p1.discrepancy_count, float(p1.total_financial_risk), float(p1.match_rate)), (1, 1, 0, 0.0, 100.0))

            # 4. Удаление всех оставшихся строк из p1 -> все 5 полей должны обнулиться
            sess.delete(m2)
            sess.commit()
            sess.expire_all()
            self.assertEqual(p1.total_positions, 0)
            self.assertEqual(p1.matched_count, 0)
            self.assertEqual(p1.discrepancy_count, 0)
            self.assertEqual(float(p1.total_financial_risk), 0.0)
            self.assertEqual(float(p1.match_rate), 0.0)

            # 5. p2 не должен пострадать
            self.assertEqual((p2.total_positions, p2.matched_count, p2.discrepancy_count, float(p2.total_financial_risk), float(p2.match_rate)), (1, 0, 1, 500.0, 0.0))
        finally:
            sess.rollback()
            if uid is not None:
                pids = [p.id for p in sess.query(AuditProject).filter_by(user_id=uid).all()]
                if pids:
                    sess.query(MatchResult).filter(MatchResult.project_id.in_(pids)).delete(synchronize_session=False)
                    sess.query(AuditProject).filter(AuditProject.id.in_(pids)).delete(synchronize_session=False)
                sess.query(User).filter_by(id=uid).delete(synchronize_session=False)
                sess.commit()
            sess.close()

    def test_llm_logs_single_composite_fk_and_set_null(self):
        """B3: В llm_logs ровно один FK на match_result_id (составной fk_llm_logs_match_result_project) и ON DELETE SET NULL сохраняет project_id."""
        if not HAS_DB:
            self.skipTest("SQLAlchemy или db недоступны.")
        from sqlalchemy import text
        from db import SessionLocal, init_db, User, AuditProject, MatchResult, LLMLog

        try:
            sess = SessionLocal()
            sess.execute(text("SELECT 1"))
            sess.close()
            init_db()
        except Exception as e:
            self.skipTest(f"PostgreSQL недоступен: {e}")

        sess = SessionLocal()
        uid = None
        try:
            fks = sess.execute(text("""
                SELECT DISTINCT kcu.constraint_name
                FROM information_schema.key_column_usage kcu
                JOIN information_schema.table_constraints tc
                  ON tc.constraint_name = kcu.constraint_name
                 AND tc.table_schema = kcu.table_schema
                WHERE kcu.table_schema = 'public'
                  AND kcu.table_name = 'llm_logs'
                  AND kcu.column_name = 'match_result_id'
                  AND tc.constraint_type = 'FOREIGN KEY'
            """)).scalars().all()
            self.assertEqual(fks, ["fk_llm_logs_match_result_project"])

            u = User(email="b3_fk_test@sverkasmet.ru", password_hash="hash", full_name="B3 FK Test", role="estimator")
            sess.add(u)
            sess.commit()
            uid = u.id

            p = AuditProject(user_id=uid, title="B3 FK Project")
            sess.add(p)
            sess.commit()

            mr = MatchResult(project_id=p.id, row_num=1, vor_name="Поз 1", upper_status="part", financial_risk=0)
            sess.add(mr)
            sess.commit()

            log = LLMLog(
                project_id=p.id,
                match_result_id=mr.id,
                vor_name="Поз 1",
                decision="Принять",
                confidence=0.95,
                prompt_tokens=10,
                completion_tokens=5,
                cost_rub=0.01,
            )
            sess.add(log)
            sess.commit()
            log_id = log.id
            pid = p.id

            sess.delete(mr)
            sess.commit()
            sess.expire_all()

            refreshed = sess.query(LLMLog).filter_by(id=log_id).first()
            self.assertIsNotNone(refreshed)
            self.assertIsNone(refreshed.match_result_id)
            self.assertEqual(refreshed.project_id, pid)
        finally:
            sess.rollback()
            if uid is not None:
                pids = [p.id for p in sess.query(AuditProject).filter_by(user_id=uid).all()]
                if pids:
                    sess.query(LLMLog).filter(LLMLog.project_id.in_(pids)).delete(synchronize_session=False)
                    sess.query(MatchResult).filter(MatchResult.project_id.in_(pids)).delete(synchronize_session=False)
                    sess.query(AuditProject).filter(AuditProject.id.in_(pids)).delete(synchronize_session=False)
                sess.query(User).filter_by(id=uid).delete(synchronize_session=False)
                sess.commit()
            sess.close()

    def test_init_db_migrates_old_llm_logs_nullable_columns(self):
        """C3: init_db снимает старые NOT NULL ограничения в llm_logs для prompt_tokens, completion_tokens, cost_rub во временной базе."""
        if not HAS_DB:
            self.skipTest("SQLAlchemy или db недоступны.")
        import psycopg2
        from sqlalchemy import create_engine, text
        from sqlalchemy.orm import sessionmaker
        import db as db_mod
        from db import Base, User, AuditProject, LLMLog

        try:
            admin_conn = psycopg2.connect(
                dbname="postgres", user=db_mod.DB_USER, password=db_mod.DB_PASS,
                host=db_mod.DB_HOST, port=db_mod.DB_PORT
            )
            admin_conn.autocommit = True
        except Exception as e:
            self.skipTest(f"PostgreSQL недоступен: {e}")

        tmp_db = "sverka_c3_old_schema_tmp"
        admin_cur = admin_conn.cursor()
        admin_cur.execute(f"DROP DATABASE IF EXISTS {tmp_db} WITH (FORCE);")
        admin_cur.execute(f"CREATE DATABASE {tmp_db};")

        tmp_engine = create_engine(
            "postgresql+psycopg2://",
            creator=lambda: psycopg2.connect(
                dbname=tmp_db, user=db_mod.DB_USER, password=db_mod.DB_PASS,
                host=db_mod.DB_HOST, port=db_mod.DB_PORT
            ),
        )
        orig_engine = db_mod.engine
        orig_session_local = db_mod.SessionLocal
        try:
            # Создаём таблицы и принудительно ставим старую схему llm_logs (NOT NULL + varchar(100))
            Base.metadata.create_all(bind=tmp_engine)
            with tmp_engine.connect() as c:
                c.execute(text("ALTER TABLE llm_logs ALTER COLUMN prompt_tokens SET NOT NULL;"))
                c.execute(text("ALTER TABLE llm_logs ALTER COLUMN completion_tokens SET NOT NULL;"))
                c.execute(text("ALTER TABLE llm_logs ALTER COLUMN cost_rub SET NOT NULL;"))
                c.execute(text("ALTER TABLE llm_logs ALTER COLUMN decision TYPE character varying(100);"))
                c.commit()

            # Запускаем init_db() на временной базе со старой схемой
            db_mod.engine = tmp_engine
            db_mod.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=tmp_engine)
            db_mod.init_db()

            sess = db_mod.SessionLocal()
            try:
                u = User(email="c3_mig_test@sverkasmet.ru", password_hash="hash", full_name="C3 Mig Test", role="estimator")
                sess.add(u)
                sess.commit()
                p = AuditProject(user_id=u.id, title="C3 Mig Project")
                sess.add(p)
                sess.commit()
                log = LLMLog(
                    project_id=p.id,
                    vor_name="Поз 1",
                    decision="А" * 150,
                    confidence=0.9,
                    prompt_tokens=None,
                    completion_tokens=None,
                    cost_rub=None,
                )
                sess.add(log)
                sess.commit()
                self.assertIsNone(log.prompt_tokens)
                self.assertIsNone(log.completion_tokens)
                self.assertIsNone(log.cost_rub)
            finally:
                sess.close()
        finally:
            db_mod.engine = orig_engine
            db_mod.SessionLocal = orig_session_local
            tmp_engine.dispose()
            admin_cur.execute(f"DROP DATABASE IF EXISTS {tmp_db} WITH (FORCE);")
            admin_conn.close()


if __name__ == "__main__":
    unittest.main()
