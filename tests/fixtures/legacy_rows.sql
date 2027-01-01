-- SYNTHETIC rows for migration tests only. Not real customers, products or stock.
SET search_path = public;
INSERT INTO category (id, name) VALUES (1,'Одяг'),(2,'Взуття'),(3,'Аксесуари'),(4,'Одяг ');   -- id 4: legacy duplicate-by-key
INSERT INTO product (id, name, price, category_id, stock, brand, sizes, gender, type, color, material, images, created_at)
VALUES (1,'TEST Футболка A',2200,1,7,'Massimo Dutti','L,XL','унісекс','футболка','чорний','бавовна','a.jpg,b.jpg',now()),
       (2,'TEST Кросівки B',3150,2,0,'Clever','36:1,37:0,38:1','жіночий','кросівки','',' ','',now()),
       (3,'TEST Без розмірів',1800,3,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,now());
INSERT INTO "user" (id, email, name, password_hash) VALUES (1,'synthetic@example.invalid','Synthetic','x');
