-- 仅对新的实验库初始化一次。没有 DROP、不更新已存在的记录。
CREATE DATABASE IF NOT EXISTS sql_agent_db CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;
USE sql_agent_db;

CREATE TABLE department (
    id INT PRIMARY KEY,
    department_name VARCHAR(100)
);

CREATE TABLE employee (
    id INT PRIMARY KEY,
    name VARCHAR(100),
    age INT,
    salary DECIMAL(10,2),
    department_id INT,
    FOREIGN KEY (department_id) REFERENCES department(id)
);

CREATE TABLE sales (
    id INT PRIMARY KEY,
    region VARCHAR(100),
    sales_amount DECIMAL(12,2),
    sale_year INT
);

START TRANSACTION;
INSERT INTO department VALUES (1, 'Engineering'), (2, 'Operations'), (3, 'Research');
INSERT INTO employee VALUES
    (1, 'Alice', 24, 6200.50, 1),
    (2, 'Bo', 28, 8400.00, 1),
    (3, 'Chen', 31, 9200.75, 2),
    (4, 'Dina', 25, 7000.00, 2),
    (5, 'Emil', 34, 11000.00, 3),
    (6, 'Bo', 28, 8650.00, 3),
    (7, 'Fang', 40, NULL, NULL);
INSERT INTO sales VALUES
    (1, 'East', 1600.00, 2024), (2, 'West', 1250.25, 2024),
    (3, 'East', 2099.90, 2025), (4, 'East', 500.00, 2025),
    (5, 'West', 1800.00, 2025), (6, 'North', NULL, 2025);
COMMIT;
