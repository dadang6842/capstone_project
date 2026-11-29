-- 생성 요청 카드 확인 처리 (GEN-03). 기존 행은 NULL(확인 안 함)로 채워지고 다른 값은 그대로
ALTER TABLE `generations` ADD COLUMN `dismissed_at` DATETIME(3) NULL;